# Upgrading

What changes when you move to a new version, and what to do before and after. Read the
section for every version between the one you run and the one you install.

---

## From v0.2.x

This release builds rules in layers, prunes by inventory, reads Git at the pushed commit, and
authorizes the CLI by Git permission. Most configurations keep working; the items under
**Before you upgrade** change what an existing setup does.

### Before you upgrade

| Change | What to do |
|---|---|
| **MongoDB stores one document per file by default.** A Mongo rule with no `update_strategy` used to store one document per key; it now stores one nested document per file (`STRATEGY_DOCUMENT`). On its next sync each file's per-key documents are replaced, with a **Shape changed** event | To keep per-key documents, set `update_strategy: "STRATEGY_KEY_VALUE"` on the rule **before** upgrading |
| **The CLI API is authorized by the caller's Git token.** JWT and the RBAC block are gone: `vt` sends a Git personal access token; syncing needs push access to the rule's repository, validating and reading tasks need read access. An `auth.opa` policy, when set, decides with the whole request | Give CI a Git token (`VARTRACK_TOKEN`) instead of a varTrack JWT; see [Authentication](../configuration/auth.md) |
| **A rule names its environments and its file, or it is refused.** There is no `default` environment, and a rule that names no file no longer syncs "every file a push touched". A rule with no `branch_map`, `file_path_map`, `branch_as_env`, `pr_as_env` or `tag_as_env`, or with neither `file_name` nor `file_path_map`, is not loaded: the Rules page lists it as *Refused* with why, and nothing runs it. `max_changed_files` is gone with that fallback (it is dropped with a warning) | Before upgrading, give every rule a `file_name` (or `file_path_map`) and its environments, in `config.cue` or the tenant's `bundle.json`; a repository's `vartrack.json` alone does not count. To keep an environment called `default`, set `branch_map: {"main": "default"}`. `vt validate-config` reports a `bundle.json` rule that would be refused |
| **A rule says how it stores, and several rules may share a datasource.** `update_strategy` and `data_structure` moved from the datasource to the rule, S3's `one_file_per_key` is gone (`STRATEGY_KEY_VALUE`), and a rule's `name` (its datasource when unset) is what webhook URLs, the web UI, the ledger and `vt --rule` carry: one rule per platform and name | Move the two settings onto the rules that wrote with them (a `config.cue` that leaves them on a datasource does not load), and change `vt --datasource` to `vt --rule` |
| **`host_key_verification: "accept-new"` needs `known_hosts_file`.** Without one it recorded nothing and verified nothing across connections | Set `known_hosts_file` to a writable path, or use `strict` |
| **`vt validate-config` fails on warnings.** It used to exit 0 when a file had only warnings | If a pipeline relied on that, fix the warnings — they are settings a sync ignores |
| **The orchestrator image builds from the repository root.** It generates its own Python stubs | `docker build -f orchestrator-service/docker/Dockerfile .` — the old context (`./orchestrator-service`) no longer builds |

### Options renamed or removed

A `config.cue`, `bundle.json` or `vartrack.json` written for v0.2.x still loads; each of these
is logged, and reported by `vt validate-config` (as a migration for a rename, a warning for a
removal):

| Option | Now |
|---|---|
| `env_as_branch`, `env_as_pr`, `env_as_tags` | `branch_as_env`, `pr_as_env`, `tag_as_env` — the old names still work |
| `prune_protection` | `prune.protection` — still read |
| `prune_last`, `prune.last` | removed: prune always runs after all of an environment's files |
| `retry_backoff` (rule) | removed: nothing read it |
| `max_changed_files` (rule) | removed: a rule reads only the files it names (`file_name`, `file_path_map`), so there is nothing to cut |
| `watcher_state_datasource` | removed: the watcher keeps no state between polls |
| a rule-level `secrets` block | removed: a rule's `secret_manager` names the entry of `secret_managers` |

### What behaves differently

- **Rules are built in layers**: `config.cue`, then the tenant's `bundle.json`, then the
  repository's `vartrack.json`, then `force`. A `bundle.json` holds only what it changes;
  options only `config.cue` sets are dropped from it with a warning. See
  [Configuration files](../configuration/index.md).
- **A push applies the newest commit of its branch**, asked of the Git server when the sync runs, so a queued or late
  webhook writes what the branch holds now, and pushes that arrive together are written once. To apply every pushed
  commit in turn, set `apply_commit: "PUSHED"` on the rule.
- **A webhook delivered twice writes once.** To write a commit again (a rotated secret, a store someone emptied), use the
  web UI's *Sync*, not a redelivery.
- **Files are read from a commit**, never from a branch that may move while they are read, from a bare mirror per
  repository under
  `GIT_CACHE_DIR`; a push that lands while a sync runs no longer changes what that sync
  reads. Give the API and the workers the same `GIT_CACHE_DIR` volume. The temporary
  `vt_gitcache_*` directories older versions left are removed at startup.
- **`GIT_SMART_REPAIR` compares content on every sink.** On MongoDB with a document strategy it used to compare only the commit a document was stamped with, so a document edited in MongoDB was not written back by a heal; it now is. Redis, ZooKeeper, S3, a Linux file, a ConfigMap and Helm used to write everything in this mode and now write only what differs.
- **A lost webhook is found.** The compose files start a new service, the scheduler (`python -m app.scheduler`), which
  runs the [Git poll](../services/orchestrator.md#the-scheduler-and-the-git-poll) every `GIT_POLL_INTERVAL` (`3m`, `0`
  is off). If you deploy the services yourself, run one. The five-minute re-sync that `celery beat`, started by hand,
  used to queue is gone: beat now runs the Git poll, and drift is healed by the watcher.
- **A sync that changes nothing does not rewrite a Helm release, a ConfigMap or a Linux file**, at any size in `AUTO`:
  no new release revision, no `post_write_commands`. The first sync of each Helm release after the upgrade still makes
  a revision, because there is no record yet of how the release was applied. `sync_mode: "GIT_UPSERT_ALL"` keeps the
  old behaviour.
- **Prune is an inventory diff**, once per environment: it deletes the keys varTrack wrote
  before that no file of the environment holds any more, keeps a key something else changed
  (`PruneSkipped`), and never deletes a key another target holds in the same key space
  (`SharedKeySpace`). Targets synced before the upgrade are matched by their rules until
  they are synced again.
- **The watcher asks the orchestrator** which rules to watch and whether each still matches
  Git; it no longer holds sink credentials. It reads `config.cue` only for
  `watcher_leader_election_datasource`.
- **The web UI covers every tenant** a user's Git account can read; the tenant field in
  Settings is gone. Old rule links keep working.
- **The gateway logs event types as `push`, `pull_request` or `other`**, never the header's
  value, and no longer logs delivery IDs or nonces.

### After you upgrade

1. Run `vt validate-config` in each repository that has a `vartrack.json`, and on each
   tenant's `bundle.json` (`vt validate-config bundle.json --tenant <id>`); fix what it
   reports.
2. Watch **Events** for `Shape changed` (MongoDB) and `SharedKeySpace` on the first syncs.
3. Check the gateway's log at startup: it refuses a `config.cue` field it does not know,
   which names the field.
