# Sinks

A sink is a datasource that varTrack writes config values into. One push can fan out to multiple sinks simultaneously — just add multiple rules pointing at different datasources.

---

## Available sinks

| Sink | Use case |
|---|---|
| [MongoDB](mongodb.md) | Feature flags, app config, tenant settings stored as documents |
| [Redis](redis.md) | Low-latency config reads, real-time feature flags |
| [ZooKeeper](zookeeper.md) | Distributed coordination config, service discovery values |
| [S3](s3.md) | Config files as objects, audit storage, batch pipelines |
| [Kubernetes ConfigMap](configmap.md) | App config for Kubernetes workloads |
| [Helm](helm.md) | Helm values files, chart config driven by Git |
| [Linux Server](linux-server.md) | Write config files directly to remote servers via SSH |
| [Git repository](git.md) | Commit files that Argo CD, Terraform pipelines and other GitOps tools read |
| [OCI registry](oci.md) | Push files as one artifact that Flux and Argo CD pull, named by its digest |
| [SQL databases](sql.md) | Config values as rows in a Postgres or MySQL table, or a database's tables as migrations kept in Git |

---

## Multi-sink fan-out

Push once, write to all of them:

```cue
rules: [
  { platform: "github", datasource: "mongo",      file_name: "config.yaml", branch_map: {main: "production"}, destination_template: "{env}-config" },
  { platform: "github", datasource: "redis",      file_name: "config.yaml", branch_map: {main: "production"}, destination_template: "{env}:cfg" },
  { platform: "github", datasource: "zookeeper",  file_name: "config.yaml", branch_map: {main: "production"}, destination_template: "/{tenant}/{env}" },
  { platform: "github", datasource: "s3",         file_name: "config.yaml", branch_map: {main: "production"}, destination_template: "{tenant}/{env}/" },
]
```

All four writes run in parallel on each push.

---

## Multiple instances of the same type

Use `tag` to run two MongoDB instances side by side:

```cue
datasources: [
  { mongo: { tag: "primary",  endpoint: "mongodb://mongo-primary:27017",  database: "app", collection: "variables" } },
  { mongo: { tag: "replica",  endpoint: "mongodb://mongo-replica:27017",  database: "app", collection: "variables" } },
]

rules: [
  { platform: "github", datasource: "mongo-primary", ... },
  { platform: "github", datasource: "mongo-replica",  ... },
]
```

The resolved datasource name is `mongo-{tag}` when a tag is set, or `mongo` when the tag is empty.

---

## Several rules on one datasource

A datasource is a server, not a place or a shape. Tag a second instance when it is a second server; when it is the same server holding something else, add a rule with its own `name`:

```cue
rules: [
  { platform: "github", datasource: "mongo", name: "mongo-kv",   update_strategy: "STRATEGY_KEY_VALUE", destination_template: "settings_{env}", ... },
  { platform: "github", datasource: "mongo", name: "mongo-docs", update_strategy: "STRATEGY_DOCUMENT",  destination_template: "documents", ... },
]
```

The rule's `update_strategy` and `data_structure` say how it stores; the sink says which it can hold, and the config does not load with one it cannot ([rule options](../configuration/rule-options.md#update_strategy)). The webhook URL, the web UI, `vt` and the events name the rule; sync limits, tenant destinations and connection settings stay with the datasource.

---

## Destination template

Every sink supports `destination_template` to control where data lands using `{env}` and `{tenant}` placeholders. See the [Destination Template](../concepts/destination-template.md) page for the full reference.
