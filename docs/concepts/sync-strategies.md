# Sync Strategies

A sync strategy controls how varTrack applies the flattened config values to a datasource. The right strategy depends on the size of your config and how often you need reads vs. writes.

---

## Strategies

=== "AUTO (recommended)"

    varTrack picks the strategy automatically based on payload size:

    - ≤ 500 keys → `GIT_UPSERT_ALL`
    - > 500 keys → `GIT_SMART_REPAIR`
    - a Helm release, a ConfigMap, a file on a Linux server and a SQL table → `GIT_SMART_REPAIR` at any size, because writing what
      is already there is not free: a Helm upgrade is a new release revision, a Linux write runs `post_write_commands`,
      a ConfigMap write is a new `resourceVersion`, a SQL row write fires the table's triggers and sends the change signal

    The size is the number of keys in one file.
    This is the default and works well for most configurations. No tuning needed.

    ```cue
    sync_mode: "AUTO"
    ```

=== "GIT_UPSERT_ALL"

    Writes every key from the flattened Git payload to the datasource, without reading what it holds first. (ZooKeeper and SQL are the exceptions: a znode or a row that already holds the value is not written again, so its version and its watches, or its triggers and `_vt_updated_at`, are left alone.)

    **Best for:** Small configs (< 500 keys), initial bootstrapping, or when you always want a clean overwrite.

    ```cue
    sync_mode: "SYNC_MODE_GIT_UPSERT_ALL"
    ```

    | | |
    |---|---|
    | Read before write | No |
    | Keys written | All |
    | Stale key cleanup | Only if `prune: true` set |
    | Best for | Small configs |

    Keys Git no longer holds are deleted only by [prune](#stale-key-pruning), in every mode.

=== "GIT_SMART_REPAIR"

    Reads what the datasource holds first and writes only what differs from Git. What is compared is the content the store holds now, not the commit that last wrote it, so a value someone changed directly in the store is written back.

    What "only what differs" means depends on how the sink stores the file:

    | Sink | Writes |
    |---|---|
    | Redis (hash or strings), ZooKeeper, MongoDB and SQL `STRATEGY_KEY_VALUE`, S3 with one object per key | only the keys whose value differs, and the sink's stamp; nothing at all when none does |
    | Redis `JSON`, MongoDB `STRATEGY_DOCUMENT` / `STRATEGY_FILE`, SQL `STRATEGY_FILE`, S3 `config.json`, a file on a Linux server, a ConfigMap, a Helm values file | the whole object, or nothing when it already holds exactly the file |
    | Helm release | one `helm upgrade`, or none (so no new release revision) when the release already [is what the sync would make it](../sinks/helm.md#unchanged-releases) |

    The task says what it left alone: *3 keys written, 812 unchanged*, or *nothing to change (812 keys already match Git)*. A sink that already holds the file keeps the stamp (commit, time) of the sync that wrote it.

    If the datasource cannot be read, every key is written, as `GIT_UPSERT_ALL` would, and the file's result says so (`sync_mode: GIT_UPSERT_ALL`, with the reason): a failed read never makes a write smaller.

    **Best for:** Large configs (> 500 keys), or datasources where minimizing write operations matters.

    ```cue
    sync_mode: "SYNC_MODE_GIT_SMART_REPAIR"
    ```

    | | |
    |---|---|
    | Read before write | Yes |
    | Keys written | Changed only (a whole object is written whole, or not at all) |
    | Stale key cleanup | Only if `prune: true` set |
    | Best for | Large configs |

---

## Setting the strategy

Override per rule in `config.cue`:

```cue
rules: [{
  platform:   "github"
  datasource: "mongo"
  file_name: "app-settings.yaml"
  branch_map: {main: "production"}
  sync_mode:  "SYNC_MODE_GIT_SMART_REPAIR"
}]
```

Or let `AUTO` decide — just omit `sync_mode` or set it to `"AUTO"`.

To write everything once without changing the rule, tick **Write even if nothing changed** in the web UI's *Sync*
panel: that one sync runs as `GIT_UPSERT_ALL`, whatever the rule or `vartrack.json` says.

Each mode can be written short (`"AUTO"`, `"GIT_SMART_REPAIR"`) or as its full proto name (`"SYNC_MODE_AUTO"`, `"SYNC_MODE_GIT_SMART_REPAIR"`); both load.

Any other value is refused, never read as `AUTO`: in `config.cue` the services do not start, in a tenant's `bundle.json` the rule is listed as *Refused*, and in a repository's `vartrack.json` the sync fails. `vt validate-config` reports it before a push.

---

## Stale key pruning

When keys are removed from your Git config file, varTrack can delete them from the datasource:

```cue
rules: [{
  platform:   "github"
  datasource: "mongo"
  file_name: "app-settings.yaml"
  branch_map: {main: "production"}
  sync_mode:  "AUTO"
  prune:      true     // delete keys present in datasource but missing from Git
}]
```

!!! warning
    `prune: true` permanently deletes keys from the datasource that are no longer in Git. Run a dry run first (the UI's *Dry run*, `vt sync --dry-run`): it reports the keys a prune would delete.

### What prune deletes

Prune runs **once per environment, after all of its files are written**, and only if none of them failed. So a key that moved from one file to another is never deleted, and there is nothing to configure for multi-file rules.

A key is stale when varTrack wrote it before and no file of the environment holds it any more. Prune deletes nothing else:

- A key somebody else put in the datasource is never deleted, with or without `protection`.
- A stale key that was **changed outside varTrack** since varTrack wrote it is kept, and reported with a `PruneSkipped` event.
- Environments that write to the same place keep each other's keys: a Redis `key_prefix` or a ZooKeeper path without `{env}` is shared by every environment.
- **So do datasources and tenants.** A datasource's name says nothing about where it writes. Two datasources on the same Redis database (same servers and `db`) with the same `key_prefix` and hash, the same ZooKeeper servers and root path write the same keys, and one never prunes a key the other still holds. A datasource on another server, or with another prefix, is not compared. The same holds for two rules on one Redis or ZooKeeper datasource: give each its own `destination_template`. MongoDB and SQL filter their documents and rows by tenant, rule and environment, so their rules never share keys, even in one collection or table.
  Who holds a key is recorded with each sync, as the key space the sync wrote to, so another tenant counts even when its schema repository cannot be read right now. A target last written by an older version has no such record and is placed by the rules until it is written again. When a prune finds another target holding keys in the same key space, the UI shows one **Shared key space** warning event for the environment (again after the sharing has ended and begun anew).
- If the rules of the tenants cannot be listed when prune runs, nothing is pruned, as when the ledger cannot be read.
- If the delete fails, the sync still succeeds. The keys stay on the list and the next sync retries them (a `PruneFailed` event).

Prune applies to sinks that keep each key separately: Redis (hash or strings), ZooKeeper, and MongoDB and SQL rules with `update_strategy: "STRATEGY_KEY_VALUE"`. A sink that replaces a whole object on every write — ConfigMap, S3, Linux server, Helm, a MongoDB rule with its default `STRATEGY_DOCUMENT` (or `STRATEGY_FILE`), Redis with the JSON structure — has no stale key to delete. Setting `prune` on one deletes no key; the one thing it does there is described next, for MongoDB's two document strategies.

### A file the rule stops reading

An environment's desired state is the files its rule names **now**: `file_name`, or the environment's entry in `file_path_map`. When a rule changes (a new `file_name`, or an environment moved to another file) and the environment is synced again, the file it read before is **let go**:

- It leaves the environment's desired state, so the environment is compared with the files the rule names and reads Synced once they match. A sync that did not write every file the rule reads for the environment (a file failed, or was not found in Git) lets nothing go. Nor does a rule whose files cannot be told from the rule alone (a `file_path_map` rule and an environment that is not one of its entries).
- With `prune` on, what the file wrote is deleted like any other key Git no longer holds. On a sink that keeps each key (Redis, ZooKeeper, MongoDB and SQL `STRATEGY_KEY_VALUE`) those are its keys, subject to `protection`, shared key spaces and the changed-outside-varTrack check above. On MongoDB's `STRATEGY_DOCUMENT` and `STRATEGY_FILE`, which keep one document per file, it is the file's **document**: it is deleted unless one of its keys matches `protection` or was changed outside varTrack, and then it is kept whole and the reason is said.
- With `prune` off nothing is deleted. The keys it wrote stay in the sink, no longer desired and not counted as drift. The Keys tab and the Diff show them as **Not in Git**, with the file that left them.
- It is said, not left to be found: a **File let go** event and a line in the task's result (*"old.yaml is no longer read by gitea/mongo for staging: let go; 12 keys it wrote were pruned"*, or *"… are left in the sink (prune is off)"*, or *"… its document was deleted"*). The file's earlier tasks and events stay. `orch_ledger_files_let_go_total` and `orch_sink_keys_left_total` count them ([metrics](../operations/monitoring.md)).

A dry run lists the keys a sync would delete this way together with the other stale keys, on the sinks that keep each key.

`prune.last` was removed: the delete is always last now. A `prune` block that only had `last` is a disabled block; write `prune: true` or `prune: {enabled: true}`.

### `prune.protection`

Glob patterns for keys that must **never** be deleted, even if they're absent from Git. A pattern is matched against the flat key, like `db.host`, before the sink formats it for its own layout:

```cue
rules: [{
  prune: {
    enabled:    true
    protection: ["SYSTEM_*", "_vt_*", "readonly.*"]
  }
}]
```

`prune_protection`, the former flat name, is still read from `bundle.json` and `vartrack.json`; `config.cue` only takes the `prune` block.

---

## Dry-run

### Full dry-run — simulate the entire sync

No writes, no deletes. Returns a full report of what would be written, changed, and deleted. The keys prune would see as stale are listed per environment under `prune.would_delete`; whether something changed one outside varTrack is only known when a real sync reads it.

```bash
# Via CLI
vt sync --file configs/app.yaml --rule mongo --env staging --dry-run

# Via HTTP
POST /v1/webhooks/mongo/dry-run
```

`@secret`-annotated fields are fetched from Vault but masked as `***` in the report.

In the web UI, **Dry run** on a rule (or on one environment) runs the same simulation for the environments you pick. It is not a sync: the Sync panel stays open and shows its log — each task's stages, the files it read, what a sync would change and why a file was refused — and ends with a verdict:

![Dry run panel for an S3 rule: production and staging selected, Dry run checked](../assets/screenshots/dry-run.png)

### Prune dry-run — simulate deletes only

See what a prune would delete without deleting it by starting a dry run: the UI's *Dry run*, `vt sync --dry-run`, or the dry-run webhook. It runs the whole pipeline, writes nothing, and its report lists the stale keys per environment (`prune.would_delete`). The web UI's *Sync* panel shows the same list before a sync that prunes, and asks you to type `prune` only when a production-like environment would lose keys.

!!! note "`prune.dry_run` was removed"
    It made every sync of a rule report its prune instead of running it, with no way to see that from the person's side. A file that still sets it loads, and the loader warns; delete the line. A rule with `prune` off deletes nothing; a dry run reports what a prune would.
