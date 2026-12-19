# Destination Template

`destination_template` is a rule-level field that controls exactly where data lands in each sink — the collection name, key prefix, znode path, file path, or release name — using placeholders resolved at sync time.

---

## Placeholders

| Placeholder | Resolved from |
|---|---|
| `{env}` | Resolved environment (e.g. `production`, `staging`, `pr-42`) |
| `{tenant}` | The tenant the rule belongs to: the tenant whose `bundle.json` layers it, or the repository owner when the rule names none |

---

## Per-sink behavior

| Sink | What it controls | Template | Resolved value |
|---|---|---|---|
| MongoDB | Collection name | `"{env}-config"` | `production-config` |
| ZooKeeper | znode root path | `"/{tenant}/{env}"` | `/acme/pr-42` |
| Redis | Key prefix | `"{env}:cfg"` | `production:cfg` |
| S3 | Key prefix | `"{tenant}/{env}/"` | `acme/production/` |
| Linux server | Full remote file path | `"/etc/app/{env}.env"` | `/etc/app/production.env` |
| Helm | Release name | `"app-{env}"` | `app-production` |
| ConfigMap | ConfigMap name | `"myapp-{env}"` | `myapp-production` |
| [Git repository](../sinks/git.md) | Folder under the datasource's `base_path` | `"checkout/{env}"` | `apps/checkout/production` |
| [SQL database](../sinks/sql.md) | The table (`STRATEGY_SCHEMA`: the database) | `"config_{env}"` | `config_production` |
| [OCI registry](../sinks/oci.md) | Folder inside the artifact, under the datasource's `base_path` | `"checkout"` | `config/checkout/values.yaml` |

A datasource is a server, and the template is how a rule says where on it. When two rules write to one datasource, give each its own template: for a ConfigMap, Helm, Linux server or Git datasource the config does not load when two rules have the same one, and for the others two rules in one place are kept apart only when they store different keys.

---

## Examples

### One template, three environments

```cue
rules: [{
  platform:             "github"
  datasource:           "mongo"
  file_name:            "configs/app.yaml"
  repositories:         ["my-org/*"]
  destination_template: "{env}-config"
  branch_map: {
    main:    "production"
    develop: "staging"
    test:    "test"
  }
}]
```

| Push branch | Resolved env | Collection written to |
|---|---|---|
| `main` | `production` | `production-config` |
| `develop` | `staging` | `staging-config` |
| `test` | `test` | `test-config` |

---

### Per-tenant isolation

```cue
destination_template: "{tenant}/{env}-config"
```

A push from tenant `acme` to `main` writes to `acme/production-config`.
A push from tenant `globex` to `main` writes to `globex/production-config`.

---

### PR preview environments

```cue
rules: [{
  platform:             "github"
  datasource:           "mongo"
  file_name:            "configs/app.yaml"
  repositories:         ["my-org/app"]
  destination_template: "{env}-config"
  pr_as_env:            true    // PR #42 → env = "pr-42"
}]
```

Each pull request gets its own isolated collection: `pr-42-config`, `pr-103-config`, etc.

---

### ZooKeeper path per tenant and environment

```cue
rules: [{
  platform:             "github"
  datasource:           "zookeeper"
  file_name:           "app-settings.yaml"
  branch_map:           {main: "production"}
  destination_template: "/{tenant}/{env}"
}]
```

Writes znodes under `/acme/production/`, `/acme/staging/`, etc.

---

## Validation

If `{env}` appears in the template, at least one environment resolution strategy must be enabled:

- `branch_as_env: true`
- `pr_as_env: true`
- `tag_as_env: true`
- `branch_map: { ... }`
- `file_path_map: { ... }`

varTrack will reject the bundle at startup if `{env}` is used with no resolution strategy configured.

---

## Fallback behavior

If `destination_template` is not set, each sink falls back to its own sink-specific configuration key (e.g. `collection` for MongoDB, `key_prefix` for Redis).
