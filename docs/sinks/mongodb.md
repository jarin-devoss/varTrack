# MongoDB Sink

varTrack writes config values to MongoDB. The rule's `update_strategy` picks the shape: **document** (one nested document per file, the default), **key-value** (one document per key), or **file** (one document per file, in the shape the file parsed to). A fourth, [`STRATEGY_SCHEMA`](#strategy_schema-indexes-validators-and-data-migrations), does not store values: it keeps a database's indexes and validators in Git.

---

## Configuration

```cue
datasources: [{
  mongo: {
    tag:             ""                         // optional — resolves to "mongo-{tag}"
    endpoint:        "mongodb://mongo:27017"
    database:        "vartrack"
    collection:      "variables"
  }
}]
```

```cue
rules: [{
  platform:        "github"
  datasource:      "mongo"
  repositories:    ["acme/payments"]
  update_strategy: "STRATEGY_DOCUMENT"          // the default; or "STRATEGY_KEY_VALUE", "STRATEGY_FILE"
}]
```

The datasource is the server, and a rule says how its values are stored there. Several rules may share one datasource: [see below](#several-rules-on-one-datasource).

`connect_timeout_ms` (default `0`: the driver's own waits) is how long the sink looks for the server before a write or a read fails. Set it (`5000` is a sensible value): with a stopped server the driver otherwise waits 20 s to connect and 30 s to find a server, more than once per operation, so the web UI keeps saying "in sync" for a minute before it says it cannot read the sink.

### With authentication

```cue
datasources: [{
  mongo: {
    endpoint:   "mongodb://mongo:27017"
    database:   "vartrack"
    collection: "variables"
    username:   "vartrack"
    password:   "secret"                       // or a Vault reference
  }
}]
```

### With TLS

```cue
datasources: [{
  mongo: {
    endpoint:    "mongodb://mongo:27017"
    database:    "vartrack"
    collection:  "variables"
    ssl:         true
    ssl_ca_path: "/etc/ssl/mongo-ca.pem"
  }
}]
```

---

## Write strategies

The examples below sync this file:

```yaml
# configs/app.yaml
database:
  host: mongo.prod.internal
max_connections: 50
regions: [eu, us]
```

!!! info "In the demo"
    The demo's one `mongo` datasource has three rules: `mongo` stores `STRATEGY_DOCUMENT` (collection `variables`), `mongo-file` stores
    `STRATEGY_FILE` (collection `files`) and `mongo-schema` keeps indexes and validators (`STRATEGY_SCHEMA`).
    The shape that keeps single keys, `STRATEGY_KEY_VALUE`, is in the end-to-end stack's `mongo-kv` rule (collection `kv_vars`), which
    the regression uses to check prune and per-key drift.

### `STRATEGY_KEY_VALUE`

Each config key is stored as a separate document, its value as a string. It is the strategy that keeps a key on its own, so it is the one a
[prune](../concepts/sync-strategies.md) can delete single keys from (a document strategy replaces the whole file's document on every sync; with prune on, it deletes the [document of a file the rule stops reading](../concepts/sync-strategies.md#a-file-the-rule-stops-reading)):

```json
{ "_vt_env": "production", "key": "database.host",   "value": "mongo.prod.internal" }
{ "_vt_env": "production", "key": "max_connections", "value": "50" }
{ "_vt_env": "production", "key": "regions.0",       "value": "eu" }
```

Reading a value: `db.collection.findOne({ _vt_env: "production", key: "database.host" }).value`

### `STRATEGY_DOCUMENT` (default)

One document per environment and file, with the config always nested under `data`. Values keep the types and arrays they have in the file:

```json
{
  "_vt_env":  "production",
  "_vt_file": "configs/app.yaml",
  "data": {
    "database":        { "host": "mongo.prod.internal" },
    "max_connections": 50,
    "regions":         ["eu", "us"]
  }
}
```

Reading a value: `db.collection.findOne({ _vt_env: "production" }).data.database.host`

A flat file (`.env`, `.properties`) is nested by the dots in its keys: `db.host=x` is stored as `data: { db: { host: "x" } }`. A file where one key is both a value and the parent of other keys (`log=on` next to `log.level=info`) has no nested form, so its sync fails and names the key. Use `STRATEGY_FILE` for such a file.

### `STRATEGY_FILE`

One document per environment and file, with `data` in the shape the file parsed to: nested for YAML, JSON, TOML and the other tree formats (as in `STRATEGY_DOCUMENT`), flat for `.env` and `.properties`:

```json
{
  "_vt_env":  "production",
  "_vt_file": "configs/app.properties",
  "data": {
    "database.host":   "mongo.prod.internal",
    "max_connections": "50"
  }
}
```

With either document strategy, every sync replaces the file's document, so keys removed from Git disappear without `prune`. Switching a rule from `STRATEGY_KEY_VALUE` to one of them removes that file's per-key documents on the next sync; switching back to `STRATEGY_KEY_VALUE` removes the file's document the same way. The orchestrator logs a warning with the number of documents removed, and the UI shows a **Shape changed** event on the environment.

!!! note "The default changed"
    A Mongo rule that sets no `update_strategy` used to store one document per key. It now stores one nested document per file. To keep per-key documents, set `update_strategy: "STRATEGY_KEY_VALUE"` on the rule; without it, the next sync replaces the per-key documents of each file with its document, logs how many it removed and shows a **Shape changed** event.

---

## Several rules on one datasource

A datasource is a MongoDB server. Two rules on it may store the same files differently, or different files, each in a collection of its own:

```cue
rules: [
  {platform: "github", datasource: "mongo", name: "mongo-kv",   repositories: ["acme/payments"],
   update_strategy: "STRATEGY_KEY_VALUE", destination_template: "settings_{env}"},
  {platform: "github", datasource: "mongo", name: "mongo-docs", repositories: ["acme/payments"],
   update_strategy: "STRATEGY_DOCUMENT", destination_template: "documents"},
]
```

Each document carries the name of the rule that wrote it (`_vt_datasource`), and a rule reads, compares and prunes only its own, so the second rule never deletes what the first wrote even when they share a collection. Give each its own `destination_template` when you can: the collections are then easy to read apart. A rule that stores values needs a collection to write to, from the datasource's `collection` or `env_as_collection`, or from its own `destination_template`; varTrack refuses a config where it has none.

---

## One write, one step

`STRATEGY_DOCUMENT` and `STRATEGY_FILE` write a file as its document plus the removal of the documents of another shape it replaces (after the rule's `update_strategy` changed). On a **replica set or a sharded cluster** those two operations are one session transaction, so a failure leaves the file as it was. Transactions need MongoDB 4.4 or later (an `env_as_collection` collection is created inside the transaction).

A **standalone** server has no transactions: varTrack asks the server once, on the first write, and logs that it falls back. There the document is replaced in one `replace_one`, and a sync that fails after writing a file puts it back from the snapshot it took before (see [A sync failed](../operations/troubleshooting.md#a-sync-failed)). `STRATEGY_KEY_VALUE` writes one document per key with one `bulk_write` and is not wrapped in a transaction: it is not atomic across keys.

---

## `STRATEGY_SCHEMA`: indexes, validators and data migrations

The file says which indexes and validators a database has, and which changes to its data run once. Start with [A database's schema from Git](../guides/database-schema.md): it says what such a rule may not do.

```cue
datasources: [{
  mongo: {
    tag:      "orders-schema"
    endpoint: "mongodb://mongo:27017"
  }
}]
```

```cue
rules: [{
  platform:             "github"
  datasource:           "mongo-orders-schema"
  update_strategy:      "STRATEGY_SCHEMA"
  repositories: ["acme/orders"]
  file_name:            "db/schema.yaml"
  branch_map: {main: "production"}
  destination_template: "orders_{env}"        // the database; unset, the datasource's `database`
  schema_shape:         "nested"
  self_heal:            true
}]
```

The datasource needs no `collection`: the file names the collections.

### The file

```yaml
collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], unique: true}
    schema: db/users.cue
    validation_action: warn
migrations:
  "0001_backfill_phone":
    collection: users
    filter: {phone: {$exists: false}}
    update: {$set: {phone: null}}
```

| Part | Keys |
|---|---|
| an index | `keys` (a list of `{field, order}`, the order 1 or -1), `unique`, `sparse`, `expire_after_seconds`, `force` |
| a validator | `schema`, the path of a CUE schema of one document in the schema repository, and `validation_action` (`warn` or `error`): [a collection's schema](#a-collections-schema) |
| a migration | `collection`, `filter`, `update` (`$set`, `$unset`, `$inc`, `$rename`); named like `0001_backfill_phone` |

Names of collections and indexes hold no dots. A `filter` or an `update` may not run JavaScript (`$where`, `$function`, `$accumulator`), and a date written in one is text, so it does not match a date field. A file that declares only empty sections is skipped like any empty file.

### The schema file

Every file is checked by a CUE schema and has to pass it (`schema.yaml.cue` in the [schema repository](../configuration/schema-registry.md) for `schema.yaml`):

```cue schema nested
collections?: [string]: #Collection
collections?: [!~"^[a-z][a-z0-9_]*$"]: error("a collection is named in lower case")
migrations?: [string]: #Migration
migrations?: [!~"^[0-9]{4}_[a-z0-9_]+$"]: error("a migration is named like 0001_backfill_phone")
[!~"^(collections|migrations)$"]: error("unknown key")

#Collection: {
	indexes?: [string]: #Index
	schema?:            #SchemaPath
	validation_action?: "warn" | "error"
}

#Index: {
	keys: [_, ...] & [...{field: string & !="", order: 1 | -1}]
	unique?:               bool
	sparse?:               bool
	expire_after_seconds?: int & >=60
	force?:                bool
}

#Migration: {
	collection: string
	filter: {...}
	update: close({$set?: {...}, $unset?: {...}, $inc?: {...}, $rename?: {...}})
}

// A path inside the schema repository: relative, no "..", no backslash, ends in .cue.
#SchemaPath: string & =~"^[A-Za-z0-9_][A-Za-z0-9_./-]*\\.cue$" & !~"(^|/)\\.\\.(/|$)"
```

```yaml data
collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], unique: true}
    schema: db/users.cue
    validation_action: warn
migrations:
  "0001_backfill_phone":
    collection: users
    filter: {phone: {$exists: false}}
    update: {$set: {phone: null}}
```

```yaml data fails
# expect: uniqe
collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], uniqe: true}
```

```yaml data fails
# expect: validator
collections:
  users:
    validator:
      required: [email]
```

```yaml data fails
# expect: schema
collections:
  users:
    schema: ../secrets.cue
```

### A collection's schema

A collection's validator is a CUE schema, the language that checks every other file: one document of the collection, in the schema repository beside the schemas of your config files.

```cue schema nested
// db/users.cue: one document of the users collection.
email!:      string & =~"^[^@]+@[^@]+$"
name?:       string
age?:        int & >=0 & <=150
role?:       "admin" | "member"
tags?:       [...string]
nickname?:   string | null
created_at?: string @bson(date)
address?: {
	city!: string
	zip?:  string
}
```

```yaml data
email: ada@example.com
age: 36
role: admin
tags: [maths, engines]
address: {city: London}
```

```yaml data fails
# expect: role
email: ada@example.com
role: owner
```

`schema: db/users.cue` is a path inside the schema repository, read at the same clone the file was just checked against: relative, with no `..` and no backslash, and it may not leave the clone through a symbolic link. The schema's top level is one document, so you can try it by hand: `cue vet -c db/users.cue one-document.yaml`.

varTrack turns the schema into the `$jsonSchema` MongoDB installs, and puts the schema's path in the validator's `title`, so the database says which file it came from. MongoDB's validator is its own dialect of JSON Schema (`bsonType`, and no `$ref`, `format` or `default`), so the conversion is a table:

| CUE | `$jsonSchema` |
|---|---|
| `name:` and `name!:` | in `required` |
| `name?:` | not required |
| `string`, `bool`, `bytes`, `null` | `bsonType`: `string`, `bool`, `binData`, `null` |
| `int` | `bsonType: ["int", "long"]` |
| `float` | `bsonType: "double"` |
| `number` | `bsonType: ["int", "long", "double", "decimal"]` |
| `string | null` | `bsonType: ["string", "null"]` |
| `"admin" | "member"` | `enum` |
| `=~"…"`, `!~"…"` | `pattern`, `not: {pattern}` |
| `>=`, `<=`, `>`, `<` | `minimum`, `maximum`, with `exclusiveMinimum` and `exclusiveMaximum` |
| `strings.MinRunes(n)`, `strings.MaxRunes(n)` | `minLength`, `maxLength` |
| `list.MinItems(n)`, `list.MaxItems(n)` | `minItems`, `maxItems` |
| `[...T]` | `bsonType: "array"`, with `items` |
| `{…}` | `bsonType: "object"`, with `properties` and `required` |
| `@bson(date)`, `@bson(objectId)`, `@bson(decimal)`, `@bson(long)`, `@bson(timestamp)` | that `bsonType` |
| a `//` comment above a field | `description` |

`@bson()` is a field attribute, like [`@secret()` and `@logger()`](../configuration/annotations.md): plain CUE has no date or ObjectId, and a document written by a driver has them.

- **A document is open**, as MongoDB documents are: the validator does not say `additionalProperties: false`, because every document has an `_id` and an application adds fields before the schema hears of them. To close one, say so in the schema: a field `[!~"^(_id|email|name)$"]: _|_` becomes `additionalProperties: false`.
- **What has no row in the table fails the sync**, naming the field, and the validator already installed stays: `db/users.cue: field total (price * qty) cannot be a MongoDB validator`. That covers a reference to another field, a comprehension, an interpolation and a function the table does not list.
- **`validation_action`** is MongoDB's `validationAction`: `error` (the default) refuses a document that fails, `warn` writes it and logs. Start with `warn` and move to `error` when the count below is 0.
- **Drift:** the validator the database holds is compared with what the schema converts to. A change to `db/users.cue` alone is drift until the rule's next sync installs it, and `self_heal` installs it.

**The count.** When a collection's validator is new or changed, the dry run and the sync count the documents already there that fail it, and say so in the plan: `change the validator of users from db/users.cue: 1,204 of about 3.1M documents fail it`. The count stops after 10 seconds (`could not count in 10 s`) and never blocks the sync.

**Repeats under a unique index.** When a file adds a unique index to a collection that already holds documents, or turns `unique` on with `force`, the dry run and the sync count the values the index's keys would meet twice, before anything runs:

| What the count finds | The plan says | What runs |
|---|---|---|
| no value repeats | `create index users.phone_1: no value repeats` | the step |
| some repeat | a problem: `collection users: index phone_1 is unique, and 3 values repeat, in 7 documents: remove the repeats, or drop unique from the index` | nothing: not even the steps before it |
| no answer in 10 seconds | `create index users.phone_1: could not count the repeats in 10 s` | the step: MongoDB itself still refuses a repeat |

The plan gives counts and never the values, because a repeated value may be somebody's phone number. A document without the field counts as the value `null`, as the index stores it, so two documents without `phone` are a repeat (`(one of them is a missing phone)`); `sparse: true` leaves such documents out, and an array holds a value once however often it repeats it. A collection that is empty or that the same file creates is not counted, and neither is an index with a collation. The count reads the collection once, for at most 10 seconds, and only while the unique index is not yet there.

### What a sync does

1. Creates the collections and indexes that are missing, and changes a validator that differs. A collection the file gives no `schema` keeps the validator it has.
2. **Rebuilds a changed index only when the file says `force: true` on it**, because a rebuild can block writes on a large collection. Without it the sync fails, names the index and changes nothing. An index made by hand with `partialFilterExpression`, `collation` or `hidden`, which the file cannot say, counts as changed, and a rebuild drops that option.
3. Runs the data migrations that have not run, in the order of their names, each with one `updateMany`, and records them in the `_vartrack_migrations` collection. One that was applied and then edited fails the file. The web UI lists them in the environment's **History** view, under *In the database*, with when each ran, how many documents it matched and changed, and a *Started* mark on one that began and was never recorded as finished.
4. With `prune`, drops the indexes the file does not name (`prune.protection` patterns keep some). Without it they are reported. **A collection is never dropped.**

Let one file own a collection: with `prune`, an index another file declares on it is an index this file does not.

A sync that fails takes back the indexes and validators it changed. A data migration that ran stays run and recorded. One may run for 240 seconds. `$set`, `$unset` and `$rename` leave the same result when run twice; a migration with `$inc` runs with its record in one transaction on a replica set. A standalone server has no transactions, so there it is recorded as `started` first: if the sync is interrupted, the next one fails and asks you to check the data.

### A database that already has its collections

A collection is state, so there is nothing to adopt: a collection and an index that are already there with the name and the spec the file gives are simply in place, and the sync counts them as unchanged. The first sync of a live database only creates what is missing.

An index the database has under **another name than the file's** is named before anything is created, because MongoDB would refuse the create: `users already has these keys as email_unique: use that name in the file`. Rename the index in the file to the database's name (or drop it by hand and let the sync create it).

A data migration on a live database runs once and is recorded, as on any other. One whose `filter` matches nothing still runs, and matches nothing.

### Size warnings

A step that rebuilds an index (`force`), creates a unique index, or runs a data migration on a collection with at least `large_collection_documents` documents (default 100000, `estimatedDocumentCount`, in the database that sync changes) is said in the dry run and in the sync's note, and still runs: `rebuild index users.email_1 (force): the index is dropped first, so queries that used it scan the collection until the new one is built: users has about 3.1M documents here`.

### Staging first

`after: {production: "staging"}` in the rule makes `production` wait until staging has applied the data migrations it would run, with the same text. Indexes and validators are state and are not waited for. How it looks, and how it ends, is the same as for [SQL](sql.md#staging-first): the sync ends with nothing written and `waiting for staging: migration 0001_backfill_phone is not applied there yet`, it is listed in *Needs attention*, and it follows when staging has synced.

### Compare two databases

**Compare with…** on the rule's page (and `GET /v1/ui/rules/{platform}/{name}/targets/{env}/compare?with_target={env}`) reads the databases of two environments and lists what one holds that the other does not: data migrations (by sha256), collections, validators and indexes. `index users.phone_1 is in staging and not in production`. See [SQL](sql.md#compare-two-databases) for the answer's shape; it is the same for both.

### Dry run and drift

A dry run lists what would be created, changed, run and dropped, and changes nothing. It can be run from a pull request on the file of its branch (`vt sync --file db/mongo.yaml --rule mongo-orders --env production --dry-run`), where it also counts the documents a new validator would fail. The keys of the file are compared with what the database holds, so a dropped index or a changed validator is out of sync. With `self_heal`, indexes and validators are put back. A data migration is never run again.

An index someone made in a collection the file names, and the file does not, is shown as an *unmanaged* row of the drift view, named `users.email_unique`, with the reason `index is in the database and not in the file`. It is shown and not counted as drift; `prune` drops it. `drift_ignore: ["users.tmp_*"]` shows the ones that match as *ignored*, as it does for a SQL database's tables.

---

## Per-environment collections

Set `env_as_collection: true` to write each environment into its own collection instead of a fixed one:

```cue
datasources: [{
  mongo: {
    database:          "vartrack"
    collection:        "configs"
    env_as_collection: true   // production → "configs_production", pr-42 → "configs_pr-42"
  }
}]
```

---

## Destination template

The `destination_template` field controls which collection data is written to:

```cue
rules: [{
  platform:             "github"
  datasource:           "mongo"
  file_name:           "app-settings.yaml"
  destination_template: "{env}-config"
  branch_map: {
    main:    "production"
    develop: "staging"
  }
}]
```

| Push branch | Collection written |
|---|---|
| `main` | `production-config` |
| `develop` | `staging-config` |
| PR #42 | `pr-42-config` |

---

## Drift detection

The watcher asks the orchestrator each poll; the orchestrator reads the keys varTrack wrote — the `key → value` documents, or the keys inside `data` and compares them with what it last synced from Git — a changed or missing key is drift ([Drift Detection](../concepts/drift-detection.md)).

Enable self-heal to restore automatically:

```cue
rules: [{
  platform:   "github"
  datasource: "mongo"
  file_name: "app-settings.yaml"
  branch_map: {main: "production"}
  self_heal:  true
}]
```
