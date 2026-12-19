"""
app/pipeline/schema_rules.py
────────────────────────────
A rule whose datasource is given a database's structure (``update_strategy: STRATEGY_SCHEMA`` on MongoDB, and every
``sql`` datasource): its files say which indexes and tables there are, and which changes to the data run once.

A wrong write to a config store is put right by the next one; a dropped column is not. So such a rule is held to more:

  * every file is checked by a schema and has to pass it (``strict_validation`` is on, whatever a layer says);
  * a pull request or a tag never changes a database;
  * only branch_map says which branch changes it: branch_as_env and file_path_map would let any branch;
  * the file is applied as it is written: no ``variables_map`` renames after the check;
  * a repository's ``vartrack.json`` cannot change where a change comes from, or how it is checked (REPO_LOCKED);
  * ``vt sync`` of a local file is refused: a change comes from Git.
"""
from __future__ import annotations

from typing import Optional

SCHEMA_STRATEGY = "STRATEGY_SCHEMA"

# The kinds that can be given a structure. The protos refuse STRATEGY_SCHEMA on any other (not_in).
_KINDS = ("mongo", "sql")

# What a repository's vartrack.json may not change on such a rule. It is read at the pushed commit, so with these a
# branch nobody reviewed could name itself production, or turn the check off.
REPO_LOCKED = frozenset({
    "branch_map", "file_path_map", "branch_as_env", "pr_as_env", "tag_as_env",
    "variables_map", "schema_shape", "strict_validation",
})

LOCAL_FILE_REFUSED = ("a database schema is synced from Git only: push the change, or use Sync of a Git commit in the "
                      "web UI (vt sync --revision); vt sync --file --dry-run only reads, and is allowed")


def is_schema_rule(rule_config: Optional[dict], datasource: str = "") -> bool:
    """Whether the rule's datasource is given a database's structure rather than config values."""
    from app.pipeline.sinks.settings import for_rule, kind_of

    rule = rule_config or {}
    name = datasource or str(rule.get("datasource") or "")
    kind = kind_of(name)
    if kind not in _KINDS:
        return False
    if kind == "sql":
        return True
    try:
        return for_rule(rule, name).get("update_strategy") == SCHEMA_STRATEGY
    except Exception:
        return False        # settings that cannot be read fail the sync with their own error, when the sink is opened


def strict_of(rule_config: Optional[dict]) -> bool:
    """strict_validation as the rule runs: always on for a database's structure."""
    return bool((rule_config or {}).get("strict_validation")) or is_schema_rule(rule_config)


def waited_for(rule: dict, tenant_id: str, after: str) -> Optional[dict]:
    """The rule whose environment *after* is, when it is not one of *rule*'s: the one other rule of the tenant that
    reads the same repository and file. None when *rule* has the environment itself. ValueError when no rule has it, or
    more than one does."""
    if after in {str(e) for e in (rule.get("branch_map") or {}).values()}:
        return None
    from app.pipeline.schema_utils import rules_from_bundle_all

    same = [r for r in rules_from_bundle_all(tenant_id)
            if r.get("datasource") != rule.get("datasource") and r.get("repo_url") == rule.get("repo_url")
            and r.get("file_name") == rule.get("file_name")
            and after in {str(e) for e in (r.get("branch_map") or {}).values()}]
    if not same:
        raise ValueError(f"after names {after}, which is an environment of no rule that reads the same repository and file")
    if len(same) > 1:
        raise ValueError(f"after names {after}, which {len(same)} rules that read the same repository and file have")
    return same[0]


def problem(rule: dict) -> str:
    """Why a database-structure *rule* (as its layers build it) is refused, or ""."""
    from app.pipeline.sinks.settings import kind_of

    sql = is_schema_rule(rule) and kind_of(str(rule.get("datasource") or "")) == "sql"
    if rule.get("adopt") and not sql:
        return "adopt applies to a sql rule only: it takes over a database that is already live"
    if not is_schema_rule(rule):
        if rule.get("after"):
            return "after applies to a database rule only: it makes an environment wait for another's migrations"
        return ""
    found = []
    environments_of = {str(env) for env in (rule.get("branch_map") or {}).values()}
    for env in sorted(rule.get("adopt") or {}):
        if env not in environments_of:
            found.append(f"adopt names {env}, which is not an environment of the rule (branch_map names "
                         f"{', '.join(sorted(environments_of)) or 'none'})")
    after = rule.get("after") or {}
    for env in sorted(after):
        if env not in environments_of:
            found.append(f"after names {env}, which is not an environment of the rule (branch_map names "
                         f"{', '.join(sorted(environments_of)) or 'none'})")
        elif after[env] == env:
            found.append(f"after: {env} waits for itself")
        else:
            chain, at = [env], after[env]
            while at in after and at not in chain:       # an environment of this rule that waits in turn
                chain.append(at)
                at = after[at]
            if at == env and len(chain) > 1:
                found.append(f"after: {' waits for '.join(chain + [env])}: they wait for each other")
    environments = [key for key in ("pr_as_env", "tag_as_env") if rule.get(key)]
    if environments:
        found.append(f"a pull request or a tag never changes a database: remove {' and '.join(environments)}")
    # branch_as_env makes every branch an environment; a file_path_map names one by the file alone, on any branch.
    any_branch = [key for key in ("branch_as_env", "file_path_map") if rule.get(key)]
    if any_branch:
        found.append(f"a push to any branch could change the database: remove {' and '.join(any_branch)}, "
                     f"and name each branch in branch_map")
    if rule.get("variables_map"):
        found.append("a schema file is applied as it is written: remove variables_map")
    return "; ".join(found)
