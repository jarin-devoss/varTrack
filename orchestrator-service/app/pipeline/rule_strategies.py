"""
What a rule's update_strategy may be, by the kind of datasource it writes to (the same table libs/go/bundle checks
when config.cue loads, for the rules a tenant's bundle.json adds on top). A datasource is a server; the rule says
what is stored there and in what shape, so which shapes the server's sink can hold is checked here. Unset is always
allowed: it is the sink's default.
"""
from __future__ import annotations

KEY_VALUE, DOCUMENT, FILE, SCHEMA = "STRATEGY_KEY_VALUE", "STRATEGY_DOCUMENT", "STRATEGY_FILE", "STRATEGY_SCHEMA"

ALLOWED: dict[str, tuple[str, ...]] = {
    "mongo":        (KEY_VALUE, DOCUMENT, FILE, SCHEMA),
    "zookeeper":    (KEY_VALUE,),
    "s3":           (KEY_VALUE, DOCUMENT, FILE),
    "linux_server": (FILE,),
    "sql":          (KEY_VALUE, FILE, SCHEMA),
}

STORES = {
    "mongo": "a document per key, a document per file, or the database's structure",
    "zookeeper": "a znode per key",
    "s3": "an object per key, or a file",
    "linux_server": "a file",
    "sql": "a row per key, a row per file, or the database's structure",
    "redis": "keys", "configmap": "a ConfigMap", "helm": "a values file", "git": "files", "oci": "an artifact",
}


def problem(rule: dict) -> str:
    """Why the rule's update_strategy or data_structure does not fit its datasource, or ""."""
    from app.pipeline.sinks.base import strategy_of
    from app.pipeline.sinks.settings import kind_of

    kind = kind_of(str(rule.get("datasource") or ""))
    if not kind:
        return ""
    try:
        strategy = strategy_of(rule)
    except ValueError:
        return f"update_strategy {rule.get('update_strategy')!r} is not a strategy"
    allowed = ALLOWED.get(kind, ())
    if strategy != "STRATEGY_UNSPECIFIED" and strategy not in allowed:
        said = (", ".join(sorted(allowed)) + " or unset") if allowed else "unset"
        return f"a {kind} datasource stores {STORES.get(kind, kind)}: update_strategy is {said}, not {strategy}"
    if rule.get("data_structure") and kind != "redis":
        return f"data_structure is for a rule that writes to a redis datasource, not a {kind} one"
    return ""
