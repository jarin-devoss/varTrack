"""
app/pipeline/stage_etl.py
──────────────────────────
Stage 2: Extract → Transform → Validate.

Order of operations per file
──────────────────────────────
  1. Parse raw file content          (loader.load)
  2. Extract root_key subtree        (rule_config["root_key"])
  3. Resolve environment string      (env_resolver.resolve)
  4. Env-aware slice                 (env_slice.resolve_env_slice)   ← NEW
  5. CUE-validate the raw flat data
  6. Apply variables_map overlay

Step 4 detail
─────────────
After root_key extraction the data may hold the settings of every environment (env_slice.py):

  At the root — keys that are environments are environment objects, the rest is the base shared by all:
    { "timeout": 30, "default": { "color": "blue" }, "predev": { "color": "red" } }
  Under the root — an object whose keys are all `default` or environments is one value per environment:
    { "color": { "predev": "green", "default": "blue" }, "age": 43 }

Which keys are environments is what the rule declares (env_slice.rule_environments): branch_map's values,
file_path_map's keys, the repository's branches with branch_as_env, its tags with tag_as_env, pr-<number>
with pr_as_env, and always the environment being synced and `default`.

If the file names neither the environment nor "default", it has nothing for this environment: it is skipped
("nothing to do", saying why), or with strict_validation it fails. Another environment's settings are never
written under it.

Auto-provision
──────────────
When the resolved env is new (e.g. "pr-42" first time), each sink is
responsible for creating the required resource:
  - MongoDB      → new collection (implicit on first insert)
  - ConfigMap    → new ConfigMap object
  - LinuxServer  → new file on disk
The resolved env string is forwarded unchanged; sinks handle provisioning.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from app.pipeline.models import PayloadContext, ETLResult, ETLFile
from app.tasks.file_collector import collect as collect_files

logger = logging.getLogger(__name__)

_DEFAULT_ROOT_KEY = "vartrack"


def _environments(rule_config: dict, env: str, repo_url: str):
    """The environments the rule declares (env_slice.rule_environments). With branch_as_env or tag_as_env they are the
    repository's branches or tags, read from the mirror the files were just read through: no call to the remote."""
    from app.pipeline.env_slice import rule_environments

    branches: list[str] = []
    tags: list[str] = []
    if rule_config.get("branch_as_env") or rule_config.get("tag_as_env"):
        try:
            from app.utils.git.mirror import get_default_mirrors

            mirrors = get_default_mirrors()
            if rule_config.get("branch_as_env"):
                branches = mirrors.refs(repo_url, "heads")
            if rule_config.get("tag_as_env"):
                tags = mirrors.refs(repo_url, "tags")
        except Exception:
            logger.debug("env_slice: could not list the refs of %s", repo_url, exc_info=True)
    return rule_environments(rule_config, env, branches, tags)


def _no_environment(exc, file_path: str, env: str) -> str:
    """Why a file keyed by environments has nothing for *env*."""
    where = f" (under {exc.path})" if getattr(exc, "path", "") else ""
    return f"{file_path} names no environment {env!r} and no 'default'{where}: nothing to write for {env}"

# A file in one of these formats may carry a top-level "$schema": an editor's hint, or (with the rule's
# schema_from_file) the file's own choice of schema. It is never config: it is taken out before the file is flattened.
_SCHEMA_KEY = "$schema"
_TREE_FORMATS = (".json", ".yaml", ".yml", ".toml")


def take_schema_key(parsed, file_path: str):
    """Remove and return the top-level ``$schema`` of a JSON, YAML or TOML file (None when it has none)."""
    if isinstance(parsed, dict) and file_path.lower().endswith(_TREE_FORMATS) and _SCHEMA_KEY in parsed:
        return parsed.pop(_SCHEMA_KEY)
    return None


_UNCHECKED = "nothing reaches a database unchecked, and this file was not checked against its schema"


def no_schema_reason(file_path: str, rule_config: dict) -> str:
    """Why a strict_validation rule fails a file that no schema checks, and how to fix it."""
    rule = f"{rule_config.get('platform', '?')}/{rule_config.get('datasource', '?')}"
    return (f"strict_validation: no schema checks {file_path} (rule {rule}): add a schema_map entry for it, "
            f"or map it to \"none\" to leave it unchecked on purpose")


def _record_metric(outcome: str, key_count: int = 0) -> None:
    """Increment ETL file/key counters; silently ignored if metrics unavailable."""
    try:
        from app.monitoring import get_metrics
        m = get_metrics()
        if m:
            m.inc_etl_file(outcome)
            if key_count:
                m.inc_etl_keys(key_count)
    except Exception:
        pass


def run_stage_etl(ctx: PayloadContext, datasource: str, tenant_id: str) -> ETLResult:
    from app.pipeline import env_resolver, nested_schema, schema_rules, transformer
    from app.pipeline.env_slice import NoEnvironment, resolve_env_slice, detect_pattern
    from app.pipeline.validator import Validator, CUEValidationError, CUEUnavailable
    from app.pipeline.secret_resolver import effective_secrets, parse_secret_fields, resolve_secrets, mask_secrets
    from app.pipeline.change_logger import parse_logger_fields
    from app.schema_registry.manager import get_schema_manager
    from app.parsers.loader import format_as, load as parse_file

    rule_config     = ctx.rule_config
    root_key        = rule_config.get("root_key", _DEFAULT_ROOT_KEY)
    variables_map   = rule_config.get("variables_map", {})
    schema_rule     = schema_rules.is_schema_rule(rule_config)
    strict_validate = schema_rules.strict_of(rule_config)
    nested          = nested_schema.is_nested_shape(rule_config)

    raw_files: list[tuple[str, str]] = collect_files(
        payload=ctx.parsed_payload,
        platform=ctx.platform,
        rule_config=rule_config,
        repo_url=ctx.repo_url,
        ref=ctx.ref,
        revision=ctx.commit_sha,
    )

    schemas    = get_schema_manager()
    schema_dir = schemas.current_schema_root(tenant_id)
    validator  = Validator(schema_dir=schema_dir if schema_dir.exists() else None)

    result = ETLResult()
    commit = schemas.schema_commit(tenant_id)
    result.schema_commit = commit if isinstance(commit, str) else ""

    # The names the rule declares as environments, read once (the environment of each file is added as it is resolved).
    environments = _environments(rule_config, "", ctx.repo_url)

    for file_path, content in raw_files:
        try:
            # A file_path_map names an environment whatever the event is, so a database rule asks this first.
            if schema_rule and (ctx.pr_number or ctx.tag):
                what = "a pull request" if ctx.pr_number else "a tag"
                result.unfed[file_path] = f"{what} never changes a database ({ctx.platform}/{datasource})"
                _record_metric("skipped")
                continue

            # ── 3. Resolve environment ────────────────────────────────────────
            env = env_resolver.resolve(
                branch=ctx.branch,
                file_path=file_path,
                pr_number=ctx.pr_number,
                tag=ctx.tag,
                branch_map=rule_config.get("branch_map", {}),
                file_path_map=rule_config.get("file_path_map", {}),
                branch_as_env=rule_config.get("branch_as_env", False),
                pr_as_env=rule_config.get("pr_as_env", False),
                tag_as_env=rule_config.get("tag_as_env", False),
            )
            if env is None:
                # Nothing names an environment for this push: it feeds none of the rule's environments. Said, not written
                # somewhere nobody declared.
                what = f"branch {ctx.branch}" if ctx.branch else (f"tag {ctx.tag}" if ctx.tag else "this push")
                result.unfed[file_path] = f"{what} feeds no environment of {ctx.platform}/{datasource}"
                _record_metric("skipped")
                continue

            # ── 1. Parse raw content ──────────────────────────────────────────
            parsed = parse_file(content, file_path)
            file_schema = take_schema_key(parsed, file_path)   # never synced as a key

            # ── 2. Extract root_key subtree ───────────────────────────────────
            # When parsed is a list (e.g. multi-doc YAML or JSON array at root),
            # root_key extraction is skipped and the whole document is used as root.
            if root_key:
                if isinstance(parsed, dict):
                    if root_key in parsed:
                        parsed = parsed[root_key]
                        logger.debug("root_key=%s extracted from %s", root_key, file_path)
                    elif root_key != _DEFAULT_ROOT_KEY:
                        logger.warning("root_key=%s not found in %s, skipping", root_key, file_path)
                        result.skipped.append(file_path)
                        continue
                    # else: _DEFAULT_ROOT_KEY not present — treat whole file as root
                else:
                    logger.debug(
                        "root_key=%s requested but parsed type=%s is not a dict; "
                        "treating whole document as root for file=%s",
                        root_key, type(parsed).__name__, file_path,
                    )

            # ── 4. Env-aware slice ────────────────────────────────────────────
            # Works for any resolved env: "pr-42", "feature/login", "v1.2.3" …
            # Falls back to "default" when the file has no key for the env. A file keyed by environments that names
            # neither is skipped, or fails under strict_validation: never another environment's settings.
            if isinstance(parsed, dict):
                try:
                    pattern = detect_pattern(parsed, env, environments)
                    parsed  = resolve_env_slice(parsed, env, environments)
                except NoEnvironment as exc:
                    reason = _no_environment(exc, file_path, env)
                    logger.warning("env_slice: %s", reason)
                    if strict_validate:
                        result.errors.append(file_path)
                        result.error_reasons[file_path] = f"strict_validation: {reason}"
                        _record_metric("error")
                    else:
                        result.unfed[file_path] = reason
                        _record_metric("skipped")
                    continue
                if pattern != "none":
                    logger.info("env_slice file=%s env=%s pattern=%s", file_path, env, pattern)

            # Re-serialise sliced dict so transformer sees clean JSON
            sliced_content = (
                json.dumps(parsed) if isinstance(parsed, (dict, list)) else content
            )

            # ── 5. Flatten + apply variables_map overlay ─────────────────────
            # CUE validates the final pushed variable names (after variables_map),
            # not the raw config keys, so transform() is called once before validate().
            flat_data = transformer.transform(
                content=sliced_content,
                file_path=file_path,
                # A nested schema sees the file's own names: they are renamed after the check.
                variables_map={} if nested else variables_map,
                env=env,
                branch=ctx.branch,
                repo=ctx.repo_url,
                pr_number=ctx.pr_number,
                tag=ctx.tag,
                root_key="",  # already extracted above
                # Already parsed: the JSON in sliced_content would otherwise be
                # re-parsed as the file's own format (.env, TOML, INI …).
                parsed=parsed if isinstance(parsed, (dict, list)) else None,
            )

            if not flat_data:
                result.skipped.append(file_path)
                continue

            # Sort flat dict by key so key order is always canonical and
            # deterministic — prevents spurious diff/re-sync on every webhook
            # when YAML/JSON parsers return sibling keys in different orders.
            flat_data = dict(sorted(flat_data.items()))

            # ── 5b. Resolve @secret-annotated fields from Vault ───────────────
            # CUE schema fields annotated with @secret() or @secret(ref="name")
            # have their values fetched from the configured secret manager.
            # This happens AFTER transform (so remapped names are resolved) and
            # BEFORE validation (so the injected values are validated).
            #
            # When dry_run=True the resolved values are immediately masked with
            # "***" so that real secrets never appear in the dry-run report.
            # The schema is chosen once per file: the rule's schema_map, the file's own $schema when the rule
            # allows it, then its name. An explicit choice that cannot be honoured fails the file here, before
            # anything is written, so a placeholder the missing schema would have resolved never reaches a store.
            choice = validator.choose(file_path, rule_config, file_schema,
                                      tenant_id=tenant_id, commit=result.schema_commit)
            if choice.error:
                logger.warning("schema error file=%s: %s", file_path, choice.error)
                result.errors.append(file_path)
                result.error_reasons[file_path] = choice.error
                _record_metric("error")
                continue
            _schema_path = choice.path
            _secret_fields: dict = {}
            _logger_fields: frozenset = frozenset()
            tree = None                     # the file as a nested schema sees it
            if _schema_path is not None and nested:
                try:
                    tree = nested_schema.tree_of(parsed, flat_data, format_as(content, file_path) == "kv")
                    marks = validator.nested_marks(_schema_path, tree)
                except ValueError as exc:
                    logger.warning("schema error file=%s: %s", file_path, exc)
                    result.errors.append(file_path)
                    result.error_reasons[file_path] = str(exc)
                    _record_metric("error")
                    continue
                _secret_fields, _logger_fields = marks.secrets, marks.loggers
            elif _schema_path is not None:
                _secret_fields = parse_secret_fields(_schema_path)
                _logger_fields = parse_logger_fields(_schema_path)
            if _secret_fields:
                # With no secret manager defined this raises SecretUnavailable: a @secret field
                # is never left holding the file's own value.
                flat_data = resolve_secrets(flat_data, _secret_fields, effective_secrets(rule_config))
                if ctx.dry_run:
                    flat_data = mask_secrets(flat_data, _secret_fields)

            # ── 6. Validate the final (remapped) output ───────────────────────
            # ok = checked and passed, warn = checked and failed without strict_validation, failed = the same
            # with it, none = nothing checked the file. A file nothing checked is never reported ok.
            validation_status = "ok"
            validation_error  = ""
            if _schema_path is None:
                validation_status = "none"
                if schema_rule or (strict_validate and choice.source == "none"):
                    # strict_validation says every file is checked; "none" in schema_map is the way to say not.
                    result.errors.append(file_path)
                    result.error_reasons[file_path] = no_schema_reason(file_path, rule_config)
                    continue
            else:
                try:
                    # The schema is shown each value as the file had it, next to the other form it reads as.
                    if nested:
                        checked = validator.validate(
                            flat_data=flat_data, file_name=file_path, strict=True, schema_path=_schema_path,
                            tree=nested_schema.with_values(tree, flat_data, _secret_fields))
                    else:
                        checked = validator.validate(
                            flat_data=flat_data, file_name=Path(file_path).name, strict=True,
                            schema_path=_schema_path,
                            own=transformer.own_forms(parsed, flat_data, variables_map))
                    validation_status = "ok" if checked else "none"
                except CUEValidationError as ve:
                    logger.warning("validation failed file=%s: %s", file_path, ve)
                    validation_error = str(ve)
                    if strict_validate:
                        # Not written, and not a quiet skip: the rule asked for strict validation.
                        result.errors.append(file_path)
                        result.error_reasons[file_path] = f"strict_validation: {ve}"
                        continue
                    validation_status = "none" if isinstance(ve, CUEUnavailable) else "warn"

            if schema_rule and validation_status != "ok":
                result.errors.append(file_path)
                result.error_reasons[file_path] = _UNCHECKED
                continue

            secret_keys = frozenset(_secret_fields)
            if nested:
                flat_data = dict(sorted(transformer.apply_variables_map(flat_data, variables_map, file_path).items()))
                secret_keys = nested_schema.renamed(secret_keys, variables_map)
                _logger_fields = nested_schema.renamed(_logger_fields, variables_map)

            result.files.append(ETLFile(
                file_path=file_path,
                env=env,
                flat_data=flat_data,
                root_key=root_key or "(whole file)",
                validation=validation_status,
                error=validation_error,
                schema=choice.name,
                schema_source=choice.source,
                schema_note=choice.note,
                logger_fields=_logger_fields,
                secret_fields=secret_keys,
                data=transformer.file_shape(parsed, flat_data, variables_map),
                source_text=content,
            ))

            outcome = "ok" if validation_status in ("ok", "none") else "validation_failed"
            _record_metric(outcome, len(flat_data))

        except Exception as exc:
            # Route unexpected exceptions to result.errors (not result.skipped)
            # so the task layer can distinguish "nothing to sync" from crashes.
            logger.exception("etl error file=%s", file_path)
            result.errors.append(file_path)
            result.error_reasons[file_path] = f"{type(exc).__name__}: {exc}"
            _record_metric("error")

    for _ in result.skipped:
        _record_metric("skipped")

    return result


def run_stage_etl_content(
    ctx:       PayloadContext,
    file_path: str,
    content:   str,
    fmt:       str,
    env:       str,
    tenant_id: str,
) -> ETLResult:
    """
    ETL Stage 2 variant for CLI sync.

    Accepts raw file content directly instead of collecting files from git.
    Runs the same parse → extract → slice → flatten → secret-resolve →
    validate pipeline as run_stage_etl, but for a single file.
    """
    from app.pipeline import nested_schema, schema_rules, transformer
    from app.pipeline.env_slice import NoEnvironment, resolve_env_slice, detect_pattern
    from app.pipeline.validator import Validator, CUEValidationError, CUEUnavailable
    from app.pipeline.secret_resolver import effective_secrets, parse_secret_fields, resolve_secrets, mask_secrets
    from app.pipeline.change_logger import parse_logger_fields
    from app.schema_registry.manager import get_schema_manager
    from app.parsers.loader import format_as, load_as

    rule_config     = ctx.rule_config
    root_key        = rule_config.get("root_key", _DEFAULT_ROOT_KEY)
    variables_map   = rule_config.get("variables_map", {})
    schema_rule     = schema_rules.is_schema_rule(rule_config)
    strict_validate = schema_rules.strict_of(rule_config)
    nested          = nested_schema.is_nested_shape(rule_config)

    # The tenant's schemas, as for a webhook sync — a CLI push is validated too.
    schema_dir = get_schema_manager().current_schema_root(tenant_id)
    validator  = Validator(schema_dir=schema_dir if schema_dir and schema_dir.exists() else None)
    result     = ETLResult()
    commit     = get_schema_manager().schema_commit(tenant_id)
    result.schema_commit = commit if isinstance(commit, str) else ""

    try:
        parsed = load_as(content, file_path, fmt)
        file_schema = take_schema_key(parsed, file_path)   # never synced as a key

        if root_key and isinstance(parsed, dict):
            if root_key in parsed:
                parsed = parsed[root_key]
            elif root_key != _DEFAULT_ROOT_KEY:
                result.skipped.append(file_path)
                return result

        if isinstance(parsed, dict):
            environments = _environments(rule_config, env, ctx.repo_url)
            try:
                pattern = detect_pattern(parsed, env, environments)
                parsed  = resolve_env_slice(parsed, env, environments)
            except NoEnvironment as exc:
                # As for a sync: skipped and said, or failed under strict_validation. Never another environment's keys.
                reason = _no_environment(exc, file_path, env)
                logger.warning("env_slice: %s", reason)
                if strict_validate:
                    result.errors.append(file_path)
                    result.error_reasons[file_path] = f"strict_validation: {reason}"
                else:
                    result.unfed[file_path] = reason
                return result
            if pattern != "none":
                logger.info("env_slice file=%s env=%s pattern=%s", file_path, env, pattern)

        sliced_content = (
            json.dumps(parsed) if isinstance(parsed, (dict, list)) else content
        )

        flat_data = transformer.transform(
            content=sliced_content,
            file_path=file_path,
            variables_map={} if nested else variables_map,
            env=env,
            branch=ctx.branch,
            repo=ctx.repo_url,
            pr_number=ctx.pr_number,
            tag=ctx.tag,
            root_key="",
            parsed=parsed if isinstance(parsed, (dict, list)) else None,
        )

        if not flat_data:
            result.skipped.append(file_path)
            return result

        flat_data = dict(sorted(flat_data.items()))

        choice = validator.choose(file_path, rule_config, file_schema,
                                  tenant_id=tenant_id, commit=result.schema_commit)
        if choice.error:
            logger.warning("schema error file=%s: %s", file_path, choice.error)
            result.errors.append(file_path)
            result.error_reasons[file_path] = choice.error
            return result
        _schema_path   = choice.path
        _secret_fields: dict      = {}
        _logger_fields: frozenset = frozenset()
        tree = None
        if _schema_path is not None and nested:
            try:
                tree = nested_schema.tree_of(parsed, flat_data, format_as(content, file_path, fmt) == "kv")
                marks = validator.nested_marks(_schema_path, tree)
            except ValueError as exc:
                logger.warning("schema error file=%s: %s", file_path, exc)
                result.errors.append(file_path)
                result.error_reasons[file_path] = str(exc)
                return result
            _secret_fields, _logger_fields = marks.secrets, marks.loggers
        elif _schema_path is not None:
            _secret_fields = parse_secret_fields(_schema_path)
            _logger_fields = parse_logger_fields(_schema_path)

        if _secret_fields:
            flat_data = resolve_secrets(flat_data, _secret_fields, effective_secrets(rule_config))
            if ctx.dry_run:
                flat_data = mask_secrets(flat_data, _secret_fields)

        # Validated strictly so a failure is seen: with strict_validation the
        # file is not written, without it the sync goes on and reports "warn".
        validation_status = "ok"
        validation_error  = ""
        if _schema_path is None:
            validation_status = "none"
            if schema_rule or (strict_validate and choice.source == "none"):
                result.errors.append(file_path)
                result.error_reasons[file_path] = no_schema_reason(file_path, rule_config)
                return result
        else:
            try:
                if nested:
                    checked = validator.validate(
                        flat_data=flat_data, file_name=file_path, strict=True, schema_path=_schema_path,
                        tree=nested_schema.with_values(tree, flat_data, _secret_fields))
                else:
                    checked = validator.validate(flat_data=flat_data, file_name=Path(file_path).name, strict=True,
                                                 schema_path=_schema_path,
                                                 own=transformer.own_forms(parsed, flat_data, variables_map))
                validation_status = "ok" if checked else "none"
            except CUEValidationError as exc:
                validation_error = str(exc)
                logger.warning("validation failed file=%s: %s", file_path, exc)
                if strict_validate:
                    result.errors.append(file_path)
                    result.error_reasons[file_path] = f"strict_validation: {exc}"
                    return result
                validation_status = "none" if isinstance(exc, CUEUnavailable) else "warn"

        if schema_rule and validation_status != "ok":
            result.errors.append(file_path)
            result.error_reasons[file_path] = _UNCHECKED
            return result

        secret_keys = frozenset(_secret_fields)
        if nested:
            flat_data = dict(sorted(transformer.apply_variables_map(flat_data, variables_map, file_path).items()))
            secret_keys = nested_schema.renamed(secret_keys, variables_map)
            _logger_fields = nested_schema.renamed(_logger_fields, variables_map)

        result.files.append(ETLFile(
            file_path=file_path,
            env=env,
            flat_data=flat_data,
            root_key=root_key,
            validation=validation_status,
            error=validation_error,
            schema=choice.name,
            schema_source=choice.source,
            schema_note=choice.note,
            logger_fields=_logger_fields,
            secret_fields=secret_keys,
            data=transformer.file_shape(parsed, flat_data, variables_map),
            source_text=content,
        ))

    except Exception as exc:
        logger.exception("etl_content error file=%s", file_path)
        result.errors.append(file_path)
        result.error_reasons[file_path] = f"{type(exc).__name__}: {exc}"

    return result
