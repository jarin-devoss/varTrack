"""
app/pipeline/sinks/__init__.py
───────────────────────────────
Eagerly imports every built-in sink so they register themselves in
BaseSink._registry before the first BaseSink.create() call.

To add a new sink:
  1. Create app/pipeline/sinks/<kind>.py
  2. Import the class below and add it to SINK_REGISTRY.
"""
from __future__ import annotations

from app.pipeline.sinks.base import BaseSink, strategy_of      # noqa: F401

from app.pipeline.sinks.mongo        import MongoSink        # noqa: F401
from app.pipeline.sinks.redis        import RedisSink        # noqa: F401
from app.pipeline.sinks.s3           import S3Sink           # noqa: F401
from app.pipeline.sinks.zookeeper    import ZookeeperSink    # noqa: F401
from app.pipeline.sinks.configmap    import ConfigmapSink    # noqa: F401
from app.pipeline.sinks.linux_server import LinuxServerSink  # noqa: F401
from app.pipeline.sinks.helm         import HelmSink         # noqa: F401
from app.pipeline.sinks.git          import GitSink          # noqa: F401
from app.pipeline.sinks.oci          import OciSink          # noqa: F401
from app.pipeline.sinks.mongo_schema import MongoSchemaSink, STRATEGY  # noqa: F401
from app.pipeline.sinks.sql          import SqlSink          # noqa: F401
from app.pipeline.sinks.sql_schema   import SqlSchemaSink    # noqa: F401

# ── Sink registry: datasource name → sink class ───────────────────────────────

SINK_REGISTRY: dict[str, type[BaseSink]] = {
    "mongo":        MongoSink,
    "redis":        RedisSink,
    "s3":           S3Sink,
    "configmap":    ConfigmapSink,
    "helm":         HelmSink,
    "linux_server": LinuxServerSink,
    "zookeeper":    ZookeeperSink,
    "git":          GitSink,
    "oci":          OciSink,
    "sql":          SqlSink,
}


def sink_class(datasource: str) -> type[BaseSink] | None:
    """The sink class for a datasource name ("mongo", "mongo-primary",
    "linux_server-web" …), or None when none is registered."""
    key = datasource.lower().replace("-", "_")
    # Strip the tag: "mongo_primary" -> "mongo", "linux_server_web" -> "linux_server".
    kind = next((k for k in sorted(SINK_REGISTRY, key=len, reverse=True)
                 if key == k or key.startswith(k + "_")), None)
    return SINK_REGISTRY[kind] if kind else None


def rule_sink_class(rule_config: dict, datasource: str) -> type[BaseSink] | None:
    """The sink class a rule's sync uses: the datasource's, and for STRATEGY_SCHEMA the sink of the database's
    structure, which is not another way of writing values but a sink of its own."""
    from app.pipeline.sinks.settings import server_of

    cls = sink_class(server_of(rule_config, datasource))
    if cls is MongoSink and strategy_of(rule_config) == STRATEGY:
        cls = MongoSchemaSink
    if cls is SqlSink and strategy_of(rule_config) == STRATEGY:
        cls = SqlSchemaSink
    return cls


def create_sink(datasource: str, rule_config: dict, tenant_id: str) -> BaseSink:
    """
    Instantiate the right sink class for the given datasource name.

    The datasource comes from the webhook URL path:
        POST /v1/webhooks/{datasource}
    Maps directly to a sink implementation:
        "mongo"        → MongoSink
        "redis"        → RedisSink
        "s3"           → S3Sink
        "configmap"    → ConfigmapSink
        "helm"         → HelmSink
        "linux_server" → LinuxServerSink
        "zookeeper"    → ZookeeperSink
        "git"          → GitSink
        "oci"          → OciSink
        "sql"          → SqlSink (SqlSchemaSink for STRATEGY_SCHEMA)

    Parameters
    ----------
    datasource:
        Datasource identifier from the webhook URL (case-insensitive,
        hyphens normalised to underscores).
    rule_config:
        Full rule config dict from the schema bundle.
    tenant_id:
        Tenant identifier for the sink's label/namespace logic.

    Raises
    ------
    ValueError
        If datasource does not map to any registered sink.
    """
    # Datasource names follow the "type-tag" convention from config.cue:
    #   "mongo-primary" → type="mongo", tag="primary"
    #   "redis-dr"      → type="redis", tag="dr"
    from app.pipeline.sinks.settings import server_of

    # The pipeline names a rule by its name; the datasource it writes to is the rule's own field.
    datasource = server_of(rule_config, datasource)
    cls = rule_sink_class(rule_config, datasource)
    if cls is None:
        raise ValueError(
            f"No sink registered for datasource {datasource!r}. "
            f"Known datasources: {sorted(SINK_REGISTRY)}"
        )
    # The sink is built from its datasource's typed settings (config.cue's block, parsed with the
    # protos) and the rule's own options; the two do not overlap.
    from app.pipeline.sinks.settings import for_rule
    settings = for_rule(rule_config, datasource)
    return cls(settings=settings, rule_config=rule_config, tenant_id=tenant_id)
