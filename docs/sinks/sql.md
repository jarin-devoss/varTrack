# SQL Sink

A Postgres or MySQL 8 database, in one of two ways. The rule's `update_strategy` picks the half:

| `update_strategy` | What the rule keeps |
|---|---|
| unset, or `STRATEGY_KEY_VALUE` | **Config values**, a row for each key, in one table |
| `STRATEGY_FILE` | **Config values**, a row for each file, in one table |
| `STRATEGY_SCHEMA` | **A database's structure**, kept in Git as numbered migrations: [A database's structure](#a-databases-structure) |

`STRATEGY_DOCUMENT` is not for a SQL rule: it stores a row for each key or for each file, and the load says so.

---

## Configuration

A datasource is a **server** and the database it writes to. varTrack never creates or drops a database: it has to exist. The table is made when it is first needed ([The table](#the-table)).

```cue
datasources: [{
  sql: {
    tag:      "config"                         // → "sql-config"
    engine:   "postgres"                       // or "mysql"
    host:     "db.example.com"
    database: "app"
    username: "vartrack"
    password: "secret"                         // or a Vault reference
    table:    "vartrack_config"                // the default
    notify_channel:  "config_changed"          // Postgres only: tell the application
  }
}]
```

```cue
rules: [{
  platform:   "github"
  datasource: "sql-config"
  repositories: ["acme/app"]
  update_strategy: "STRATEGY_KEY_VALUE"       // the default; or "STRATEGY_FILE"
  file_name:  "config/app.yaml"
  branch_map: {develop: "staging", main: "production"}
  self_heal:  true
}]
```

| Setting | Default | What it is |
|---|---|---|
| `engine` | required | `postgres` or `mysql` |
| `host`, `database`, `username` | required | |
| `port` | 5432 or 3306 | |
| `password` | none | A string, `{value}`, `{file}` or `{ref}`. Never logged |
| `table` | `vartrack_config` | The table values go to when the rule has no `destination_template`. Letters, digits and `_`, at most 63 |
| `notify_channel` | none | Postgres only: [Telling the application](#telling-the-application) |
| `ssl` | `false` | Connect over TLS, and check the server's certificate and name |
| `ssl_ca_path` | the system's CAs | The CA that signed the server's certificate. Implies `ssl` |
| `ssl_allow_invalid_certificates` | `false` | Encrypt, and check neither the certificate nor the name |
| `connect_timeout_ms` | 10 s | How long to wait to reach the server |
| `lock_timeout` | 10 s | How long to wait for another sync of the same environment, and for a row's lock |

The rule's `key_format` is `dot` (the default: `database.host`) or `flat` (`database_host`, for an application that reads keys as environment variable names). `STRATEGY_FILE` ignores it: the row holds the file as it parsed.

**Connect to the database itself**, not through a pooler in transaction mode (PgBouncer's `pool_mode = transaction`): the environment's lock belongs to one session.

**Give the user the rights on the one table.** It needs `SELECT`, `INSERT`, `UPDATE` and `DELETE` on the table, and `CREATE` where the table does not exist yet.

---

## Write strategies

### `STRATEGY_KEY_VALUE`

One row for each key of the file, as the other key stores keep one entry for each key:

| `key` | `value` | `_vt_tenant` | `_vt_datasource` | `_vt_env` | `_vt_commit` | `_vt_file` |
|---|---|---|---|---|---|---|
| `database.host` | `db.prod.internal` | `acme` | `sql-config` | `production` | `a1b2c3d4e5f6` | `config/app.yaml` |
| `database.port` | `5432` | `acme` | `sql-config` | `production` | `a1b2c3d4e5f6` | `config/app.yaml` |

The value is text. An application reads a number or a boolean as text and converts it, as it does for Redis and for the environment. A key a file stops having is **pruned**: its row is deleted, with the rest of the sync ([One write, one step](#one-write-one-step)).

### `STRATEGY_FILE`

One row for each file. `data` holds the file in the shape it parsed to (JSON, in a `jsonb` column on Postgres and a `json` column on MySQL), `content` holds the file itself, and `format` says which format `content` is in:

| `data` | `content` | `format` | `_vt_file` |
|---|---|---|---|
| `{"database": {"host": "db.prod.internal"}}` | the file's own text, comments and all | `yaml` | `config/app.yaml` |

`content` is the file byte for byte while it is in the format Git has it in. The rule's `file_format` writes it in another (`json`, `yaml`, `toml`, `env`, ...) and `format` says which. An application that wants a tree reads `data`; one that wants the file reads `content`. A file that cannot be written in the format `file_format` names fails the sync and names the key.

A file the rule stops reading is **let go**: its row is deleted.

### Changing strategy

A rule that changes its `update_strategy` finds the other shape's rows for each file it writes next, and deletes them in the same transaction as the write. The sync says how many (`replaced`) and the web UI shows a **Shape changed** event, as for MongoDB.

---

## One write, one step

Everything a sync does to an environment happens in **one database transaction**: the rows of every file, the keys that were pruned, the files that were let go, and the change signal. The sink keeps what each file asks for, and writes it once every file of the sync has succeeded, as the Git sink commits once for an environment.

A failure in any of it leaves the table **exactly as it was**: a file that fails to read, a statement the database refuses, a connection that drops. An application therefore never reads half an environment: a new key and the removal of the old one it replaces appear at the same instant. A transaction that rolled back is reported like any failed sync, and the files are reported `rolled_back`.

Two syncs of one environment take turns: the second waits for the first, up to `lock_timeout`, and then writes on top of it. On Postgres the wait is an advisory lock that ends with the transaction; on MySQL it is a named lock (`GET_LOCK`) that the sync frees. A worker that dies frees either, since the database owns it. A sync that cannot get the lock in time is retried, as a passing failure.

Rows are written in the order of their `_vt_id`, up to a thousand to a statement, so two writers cannot deadlock on each other's rows. Every value is a query parameter, never part of the SQL text: a value `'; DROP TABLE x; --` is stored as that text. The table's name is the only thing built into a statement, and it must be letters, digits and `_`.

---

## Unchanged rows

A row that already holds the value is **never written again**, in any mode. Writing a row is not free in a database: it fires the table's triggers, moves `_vt_updated_at`, sends the change signal and puts a record in the log a replica follows. The sink reads the rows it is about to write first, writes only the ones that differ, and says how many it left alone (`unchanged`). The file rows are compared by `data`, `content` and `format`, so a comment that changed in `content` is a change.

An unchanged row keeps the `_vt_commit` of the write that last changed it, so `_vt_commit` answers "which commit set this value". A sync that changes nothing runs no transaction at all, and is reported as unchanged.

A row someone edited by hand is different from what Git has, so the next sync writes it back. **Write even if nothing changed** in the web UI, and `GIT_UPSERT_ALL`, write every row again.

---

## The table

One table holds both shapes. The first write of an environment makes it with `CREATE TABLE IF NOT EXISTS`:

| Column | Holds |
|---|---|
| `_vt_id` | The primary key: the SHA-256, in hex, of the row's identity (tenant, the rule's name, environment, `key` or `file`, and the key or the path) |
| `_vt_tenant`, `_vt_datasource`, `_vt_env` | Whose row it is: `_vt_datasource` holds the name of the rule that wrote it. Environments never share keys, and neither do two rules on one datasource, even in one table |
| `key`, `value` | A `STRATEGY_KEY_VALUE` row's key and its text value |
| `data`, `content`, `format` | A `STRATEGY_FILE` row's parsed shape, its text and the format of that text |
| `_vt_managed_by`, `_vt_repo`, `_vt_branch`, `_vt_commit`, `_vt_file` | Who wrote it: `vartrack`, the repository, the branch, the first 12 characters of the commit and the file |
| `_vt_updated_at` | When the row last changed |

An application reads `SELECT value FROM vartrack_config WHERE _vt_env = 'production' AND key = 'database.host'`.

A table that exists and has no `_vt_id` column is **not** varTrack's: the sync fails with `table X is not a varTrack table: it has no _vt_id column`, and the table is never altered. When the database user may not create the table, the sync says so and gives the statement to run once by hand.

Secrets are written as values, like on MongoDB and Redis. **The column is not encrypted by varTrack:** keep a secret out of it, or rely on the database's own encryption and rights.

---

## Telling the application

A table wakes nobody on its own. A Postgres datasource sets `notify_channel`, and a sync that changed a row sends `pg_notify` on it, inside the transaction. Postgres delivers a notification when its transaction commits, so an application never hears about a change that was rolled back, and a sync that changed nothing sends nothing.

```sql
LISTEN config_changed;
```

The payload is JSON and names no key and no value (Postgres caps a payload at 8,000 bytes, and a value may be a secret):

```json
{"tenant": "acme", "datasource": "sql-config", "env": "production", "table": "vartrack_config", "commit": "a1b2c3d4e5f6", "written": 2, "deleted": 0}
```

The application reloads on it and reads the table. MySQL has no `NOTIFY`: poll `SELECT MAX(_vt_updated_at) FROM vartrack_config WHERE _vt_env = 'production'`, which moves only when a row changed. `notify_channel` on a MySQL datasource is refused at load.

---

## Destination template

The rule's `destination_template` names the **table** of an environment, as it names the collection on MongoDB:

```cue
destination_template: "config_{env}"      // config_staging, config_production
```

`{env}` is the environment's name with every character but a letter, a digit and `_` written as `_` (`release/1.0` is `release_1_0`), and `{tenant}` the tenant's. A name that is not a plain identifier (letters, digits and `_`, at most 63) fails the sync before anything connects. Without one, a sync writes the datasource's `table`. For `STRATEGY_SCHEMA` the same template names the database.

---

## Drift detection

The watcher asks the orchestrator each poll; the orchestrator reads the rows varTrack wrote and compares them with what it last synced from Git. A changed or missing key is drift, and `self_heal: true` puts it back with a sync ([Drift Detection](../concepts/drift-detection.md)). `drift_ignore` and `prune.protection` match the key as Git has it.

A table cannot say who changed a row, so the drift report says what it can: `changed outside varTrack after varTrack last wrote it at 2026-12-14 09:12:03 UTC`. On Postgres with `track_commit_timestamp = on` it also says when the edit was committed. For who, use a trigger or the database's audit log.

---

## A database's structure

A rule with `update_strategy: "STRATEGY_SCHEMA"` changes a database's structure. A sync runs the migrations the database has not run yet, in the order of their names, and records each one in a history table. A migration that ran is never run again. Start with [A database's schema from Git](../guides/database-schema.md) if this is your first one. The rest of this page is about that half.

A table of config values (one with a `_vt_id` column) is not part of the structure: it changes with every sync of a values datasource, so [Drift](#drift) leaves it out.

---

## Configuring a structure rule

A datasource is a **server**, and the database it connects to first. The rule's `destination_template` names the **database** a sync of an environment changes, as it names the database on MongoDB; without one, a sync changes the datasource's `database`. varTrack never creates or drops a database: it has to exist.

```cue
datasources: [{
  sql: {
    tag:      "orders"                         // → "sql-orders"
    engine:   "postgres"                       // or "mysql"
    host:     "db.example.com"
    database: "orders"
    username: "vartrack"
    password: "secret"                         // or a Vault reference
    ssl:      true
    ssl_ca_path: "/etc/ssl/db-ca.pem"
  }
}]
```

```cue
rules: [{
  platform:   "github"
  datasource: "sql-orders"
  repositories: ["acme/orders"]
  update_strategy: "STRATEGY_SCHEMA"          // a database's structure; unset is config values
  file_name:  "db/schema.yaml"
  branch_map: {develop: "staging", main: "production"}
  destination_template: "orders_{env}"        // the database; without it, the datasource's `database`
  schema_shape: "nested"
}]
```

One rule serves every environment: `develop` changes `orders_staging` and `main` changes `orders_production`, on the same server. Each database has its own history table, its own lock and its own fingerprint, so a migration can be in staging and not yet in production. Staging on another server is another datasource and another rule, as for every sink. Two rules may share one server: each changes its own databases.

`{env}` is the environment's name with every character but a letter, a digit and `_` written as `_` (`release/1.0` is `release_1_0`), and `{tenant}` the tenant's. A name that is not a plain identifier (letters, digits and `_`, at most 63) is refused before anything connects.

| Setting | Default | What it is |
|---|---|---|
| `engine` | required | `postgres` or `mysql` |
| `host`, `database`, `username` | required | `database` is the one the sink connects to first, and the one a rule without `destination_template` changes |
| `port` | 5432 or 3306 | |
| `password` | none | A string, `{value}`, `{file}` or `{ref}`. Never logged |
| `ssl` | `false` | Connect over TLS, and check the server's certificate and name |
| `ssl_ca_path` | the system's CAs | The CA that signed the server's certificate. Implies `ssl` |
| `ssl_allow_invalid_certificates` | `false` | Encrypt, and check neither the certificate nor the name |
| `connect_timeout_ms` | 10 s | How long to wait to reach the server |
| `statement_timeout` | 240 s | How long one migration may run. Keep it below 300 s, where the worker stops a task |
| `lock_timeout` | 10 s | How long to wait for another sync of the database, and for a table's lock |
| `history_table` | `vartrack_schema_history` | The table that records the migrations that ran |
| `schema_fingerprint` | `true` | Report a change made to the tables by hand ([Drift](#drift)) |
| `large_table_rows` | 100000 | A migration that locks or rewrites a table with at least this many rows (in the database it changes) is reported: [Lock and size warnings](#lock-and-size-warnings) |

The rule's `update_strategy` is `STRATEGY_SCHEMA`. Unset it is config values ([Write strategies](#write-strategies)), and a file of migrations in a values rule fails with `a file of migrations needs update_strategy: "STRATEGY_SCHEMA" on its rule`.

**Connect to the database itself**, not through a pooler in transaction mode (PgBouncer's `pool_mode = transaction`): the sync's lock and its time limits belong to one session.

**Give the user rights only on the databases a rule may change.** It needs what the migrations need, and the right to create the history table.

---

## The file

```yaml
migrations:
  "0001_init":
    sql: CREATE TABLE users (id bigserial PRIMARY KEY, email varchar(255) NOT NULL UNIQUE);
  "0002_add_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32);
  "0003_phone_index":
    sql: CREATE INDEX CONCURRENTLY users_phone ON users (phone);
    transaction: false
  "0004_drop_legacy":
    sql: DROP TABLE legacy_orders;
    destructive: true
    removes: {tables: [legacy_orders]}
```

A migration is named with four digits, an underscore and lower-case words (`0002_add_phone`). The name is its identity in the database, so it has to be unique across every file that writes to that database.

| Key | |
|---|---|
| `sql` | required |
| `transaction` | Postgres only. `false` for a statement Postgres refuses inside a transaction, such as `CREATE INDEX CONCURRENTLY`. The migration then holds one statement |
| `destructive` | The author's statement that this drops or empties something. The [schema](#the-schema) checks it; the sink does not read the SQL to decide |
| `leaves` | What the step leaves in the database: [What a migration leaves](#what-a-migration-leaves) |
| `removes` | What a `destructive` step takes away. The schema requires it when the SQL drops something |

A file may also hold [`definitions`](#definitions): the views and functions that sit over the tables.

---

## The schema

Every file is checked by a CUE schema and has to pass it: `strict_validation` is always on for this sink. Put the schema in the [schema repository](../configuration/schema-registry.md), as `schema.yaml.cue` for a file named `schema.yaml`, or name it with `schema_map`.

This one refuses `DROP`, `TRUNCATE` and `DELETE FROM` unless the migration says `destructive: true`, so a reviewer sees it on the pull request. A `destructive` migration whose SQL says `DROP` also has to say what it `removes`:

```cue schema nested
migrations: [string]: #Migration
migrations: [!~"^[0-9]{4}_[a-z0-9_]+$"]: error("a migration is named like 0001_add_users")
definitions: [string]: #Definition
definitions: [!~"^[a-z][a-z0-9_]*$"]: error("a definition is named like active_users")
[!~"^(migrations|definitions)$"]: error("unknown key")

#Migration: {
	sql:         string & !=""
	destructive: *false | bool
	transaction: *true | bool
	leaves?:     #Objects
	removes?:    #Objects
	if !destructive {
		sql: !~"(?i)\\b(drop|truncate)\\b|\\bdelete\\s+from\\b"
	}
	if destructive && sql =~ "(?i)\\bdrop\\b" {
		removes: #Objects
		_named:  len(removes.tables) + len(removes.columns) + len(removes.indexes) + len(removes.constraints) + len(removes.views)
		_named:  >0
	}
}

#Objects: {
	tables:      *[] | [...#Table]
	columns:     *[] | [...#Column]
	indexes:     *[] | [...#Table]
	constraints: *[] | [...#Column]
	views:       *[] | [...#Table]
}

#Table:  =~"^([a-z_][a-z0-9_]*\\.)?[a-z_][a-z0-9_]*$"
#Column: =~"^([a-z_][a-z0-9_]*\\.){1,2}[a-z_][a-z0-9_]*$"

#Definition: #View | #Function

#View: {
	view:  string & !="" & !~"(?i)^\\s*create\\b"
	uses?: [...#Name]
}

#Function: {
	function: =~"(?i)^\\s*create\\s+or\\s+replace\\s+function\\s"
	uses?:    [...#Name]
}

#Name: =~"^[a-z][a-z0-9_]*$"
```

```yaml data
migrations:
  "0001_init":
    sql: CREATE TABLE users (id bigserial PRIMARY KEY);
    leaves: {tables: [users], columns: [users.id]}
  "0002_drop_legacy":
    sql: DROP TABLE legacy_orders;
    destructive: true
    removes: {tables: [legacy_orders]}
definitions:
  active_users:
    view: SELECT id, email FROM users WHERE deleted_at IS NULL
  big_orders:
    view: SELECT id, user_id FROM orders WHERE total > 1000
    uses: [active_users]
```

```yaml data fails
# expect: 0002_drop_legacy
migrations:
  "0002_drop_legacy":
    sql: DROP TABLE legacy_orders;
```

```yaml data fails
# expect: active_users
definitions:
  active_users:
    view: CREATE VIEW active_users AS SELECT id FROM users
```

```yaml data fails
# expect: Active_Users
definitions:
  Active_Users:
    view: SELECT id FROM users
```

```yaml data fails
# expect: 0002_drop_legacy
migrations:
  "0002_drop_legacy":
    sql: DROP TABLE legacy_orders;
    destructive: true
```

```yaml data fails
# expect: 0002_drop_legacy
migrations:
  "0002_drop_legacy":
    sql: DROP TABLE legacy_orders;
    destructive: true
    removes: {tables: []}
```

```yaml data fails
# expect: Users-Phone
migrations:
  "0003_phone_index":
    sql: CREATE INDEX users_phone ON users (phone);
    leaves: {indexes: [Users-Phone]}
```

```yaml data fails
# expect: phone
migrations:
  "0003_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32);
    leaves: {columns: [phone]}
```

```yaml data fails
# expect: transacton
migrations:
  "0001_init":
    sql: CREATE TABLE users (id bigserial PRIMARY KEY);
    transacton: false
```

The check is a pattern over the text, not a SQL parser: it catches the common statements, not every way to lose data. Your own schema can be stricter.

---

## What a sync does

1. Takes a lock on the database, so two syncs never run at once. A second one waits `lock_timeout`, then is retried later.
2. Refuses a database that holds tables and no history ([taking it over](#taking-over-a-live-database)); otherwise creates the history table when there is none.
3. Compares the file with the table:

| The migration is | Then |
|---|---|
| not in the table | it runs, in name order |
| in the table, same SQL | nothing |
| in the table, different SQL | the file **fails** and nothing runs: write the change as a new migration |
| in the table, removed from the file | reported, and left applied |

4. Runs each pending migration and records it.

**Postgres** runs a migration and records it in one transaction, so a failed one leaves nothing. A migration may not say `BEGIN` or `COMMIT` itself.

**MySQL** commits each schema statement by itself, so a migration holds **one statement**; a second one is refused before anything runs. That also refuses a trigger or a procedure with a `BEGIN … END` body.

**A migration that fails stops the file.** The ones before it stay applied and recorded, and the result says where it stopped: `applied 2 of 4, failed at 0003_phone_index: …`. Nothing is rolled back and no later sync undoes it. The file is not retried until a new commit or **Sync**; a lost connection or a lock held by something else is retried.

The **history table** holds `id`, `sha256`, `sql_text`, `commit_sha`, `applied_at`, `duration_ms`, `rule`, `file`, `how`, `seen_sha256` and `seen_text`. `how` says how the row came to be (`ran` for a migration varTrack ran, `defined` for a [definition](#definitions)); `seen_sha256` and `seen_text` are set for a definition only. Its row `_fingerprint` is the sink's own. varTrack makes the table itself.

The web UI lists the rows in the environment's **History** view, under *In the database*, newest first, with how each came to be (*Ran*, *Found done*, *Adopted*, *Made*), when, and how long it took. `GET /v1/ui/rules/{platform}/{name}/targets/{env}/history` answers the same.

### A statement that ran and was not recorded

A MySQL migration, or a Postgres one with `transaction: false`, is recorded after its statement ran. A worker that dies between the two leaves the change without its row, and the next sync fails with the database's own error (`table already exists`). Look at the database, then either undo the change by hand and **Sync** again, or insert the row yourself: `sha256` is the SHA-256 of the migration's `sql`, exactly as the YAML gives it.

A failed `CREATE INDEX CONCURRENTLY` can also leave an invalid index, which you drop by hand before trying again.

---

## What a migration leaves

A database may already have what a migration would make: someone ran it by hand, or another tool did. A migration can say what it leaves behind, and what it removes, and the sink then looks before it runs the step and after.

```yaml
migrations:
  "0004_phone_index":
    sql: CREATE INDEX CONCURRENTLY users_phone ON users (phone);
    transaction: false
    leaves: {indexes: [users_phone]}
  "0005_split_name":
    sql: ALTER TABLE users ADD COLUMN first_name text, ADD COLUMN last_name text;
    leaves: {columns: [users.first_name, users.last_name]}
  "0006_drop_legacy":
    sql: DROP TABLE legacy_orders;
    destructive: true
    removes: {tables: [legacy_orders]}
```

`leaves` and `removes` name `tables`, `columns` (`table.column`), `indexes`, `constraints` (`table.constraint`) and `views`. A table in another schema than the connection's is written `billing.invoices`, and a column `billing.invoices.total`. A MySQL index may be written as `orders_created` or `orders.orders_created`.

**Before the step**, which is not recorded yet:

| The database | Then |
|---|---|
| none of it is as the step says | the step runs |
| all of it is | the step is recorded with `how = found` and does not run: `found migration 0004_phone_index: index users_phone is already there` |
| some of it is | the file fails and nothing is recorded: `migration 0005_split_name is half done: column users.first_name is there, column users.last_name is not there: finish it by hand, or split it` |

**After the step**, and before its row is written, every name is checked again, and an index has to be valid. On Postgres, in a transaction, a step that fails the check is rolled back as a whole. On MySQL, and on Postgres with `transaction: false`, the statement has run, so the step is not recorded and the file fails with `column users.last_name is not there after it ran`; the next sync finds it done or half done, as above.

The history table's `how` column says how each row came to be: `ran`, `adopted` or `found`.

---

## Definitions

A view or a function is not a step that runs once: it is what the database should have, so the file says it as state and varTrack makes it again whenever Git's text of it changes.

```yaml
definitions:
  active_users:
    view: SELECT id, email, phone FROM users WHERE deleted_at IS NULL
  order_total:
    function: |
      CREATE OR REPLACE FUNCTION order_total(o bigint) RETURNS numeric
      LANGUAGE sql STABLE AS $$ SELECT sum(price * qty) FROM order_lines WHERE order_id = o $$
  big_orders:
    view: SELECT id, user_id FROM orders WHERE order_total(id) > 1000
    uses: [order_total]
```

| Key | |
|---|---|
| `view` | The query. varTrack writes `CREATE OR REPLACE VIEW <name> AS <query>`. Postgres and MySQL |
| `function` | The whole statement, which must begin `CREATE OR REPLACE FUNCTION <name>(`. **Postgres only**: MySQL has no `CREATE OR REPLACE FUNCTION`, and a file that names one for MySQL fails before anything runs |
| `uses` | What has to be made first. Without it, definitions go in name order. A name that is not a definition of the file, or a circle, fails the file |

A name is lower-case words (`active_users`), and a definition has exactly one of `view` or `function`.

**A sync** runs the migrations first, then each definition that is:

- new, or gone from the database (a migration that moved a view out of the way, with `destructive` and `removes: {views: [...]}`, is followed by its definition in the same sync);
- changed in Git;
- with `self_heal`, changed by hand: the database's own text of it is not the one varTrack saw when it made it.

The dry run lists them as `create view active_users`, `replace view active_users`, `replace function order_total` and `drop view big_orders`.

**Postgres** makes all of them in one transaction, so a failure leaves none. **MySQL** makes them one at a time, and the failure names those already made (`already made: create view active_users`).

**A view whose columns change** is refused by Postgres when it is replaced. varTrack then drops it, and the definitions that `uses` it, and makes them again in order, in the same transaction. If something that is not a definition depends on the view, the sync fails and names it, and nothing was changed: add the definition to `uses`, or write a migration that moves it out of the way.

Each definition is recorded as `definition:<name>` with `how = defined`: `sha256` is the hash of Git's text, and `seen_sha256` the hash of the text the database held right after varTrack made it (`pg_get_viewdef`, `pg_get_functiondef`, MySQL's `VIEW_DEFINITION`), with that text itself in `seen_text`. The database rewrites a view's text when it makes it (casing, aliases, casts, line breaks), so Git's text and the database's differ even when nothing changed; the text kept in `seen_text` is what the database's text now is compared with, in the same wording.

The web UI's *Keys* tab shows a definition changed by hand as an *unmanaged* row with a **Show the change** button. It opens the lines that differ between the text as varTrack made it and the text now, with Git's text on its own tab, and says whether `self_heal` puts it back. `GET /v1/ui/rules/{platform}/{name}/targets/{env}/definitions/{definition}` answers the same (only a definition varTrack made; any other name is 404; each text is cut at 200,000 characters).

### `self_heal` and `prune`

On a rule for this sink these two settings act **on definitions only**, never on tables: a table is dropped only by a migration.

| Setting | A definition... |
|---|---|
| `self_heal` | changed by hand is made again from Git at the next sync of the environment (a push, or **Sync**). A definition changed by hand is shown and not counted as drift, so the watcher does not start a sync for it |
| `prune` | that Git no longer has is dropped. Never with `CASCADE`: if something still depends on it, the sync fails and names it. `prune.protection` patterns match the definition's name |

Without `prune` a definition removed from Git stays in the database, and the result says so.

---

## Taking over a live database

A database that holds tables and has no varTrack history is **refused**. The sink changes nothing, not even the history table, and says:

> `the database orders_production already holds 14 tables and no varTrack history: to take it over, add to the rule in config.cue adopt: {production: {through: "<the last migration it already has>", shape: "4f1c9a…"}}`

The dry run says the same. The long digit string is the SHA-256 of the database's **shape**: its base tables, columns, indexes and constraints, as [Drift](#drift) keeps them. To take the database over, the operator puts it in the rule in `config.cue`, in a pull request a reviewer approves:

```cue
rules: [{
  platform:   "github"
  datasource: "sql-orders"
  repositories: ["acme/orders"]
  update_strategy: "STRATEGY_SCHEMA"
  file_name:  "db/schema.yaml"
  branch_map: {develop: "staging", main: "production"}
  destination_template: "orders_{env}"
  adopt: {
    production: {through: "0002_create_orders", shape: "4f1c9a6e2b7d03a18c5e9f4b6d2a7c1e0b3f58a9d4c6e7120a3b5c8d9e1f2a4b"}   // as the refusal gave it
  }
}]
```

`adopt` is a map from an environment to `{through, shape}`, as `file_path_map` is. `staging` has no entry, so its database is built from the file. Only `config.cue` sets it: a repository's `vartrack.json` cannot take a database over.

The next sync, with the lock held:

1. Reads the database's shape. If its SHA-256 is not `shape`, **nothing happens**: `the database orders_production changed since adopt was written: its shape is now 7be20d…`. A database that is not the one that was reviewed is not taken over.
2. Checks that every migration up to `through` that says what it `leaves` or `removes` is in that state.
3. Records those migrations with `how = adopted`, keeps the shape, and runs the ones after `through`. The dry run's line is `adopt migrations 0001_init to 0002_create_orders`, and the result `adopted migrations 0001_init to 0002_create_orders`.

Once the history holds migrations, `adopt` does nothing, and the dry run says `adopt is done: it can be removed from the rule`.

The shape is always pinned: there is no way to say "any shape". With `schema_fingerprint: false` the sink does not claim the whole database, so it is not refused for holding tables; when the first migration of an empty history then fails because its table exists, the error ends with `this database already has it: if it is live, take it over with adopt`.

---

## Lock and size warnings

Some statements lock a table, or rewrite it. When one of them is in a migration that is about to run, and the table has at least `large_table_rows` rows **in the database that sync changes**, the dry run and the sync's note say so. A warning never stops a sync: stopping is the schema's job, and your own CUE can refuse a non-concurrent index.

| Engine | Statement | Warning |
|---|---|---|
| Postgres | `CREATE INDEX` without `CONCURRENTLY` | blocks writes to the table while it builds |
| Postgres | `ALTER TABLE … ALTER COLUMN … TYPE` | rewrites the table, blocking reads and writes |
| Postgres | `SET NOT NULL`, or `ADD CONSTRAINT` (foreign key or check) without `NOT VALID` | reads the whole table under a lock |
| MySQL | `ALTER TABLE` with `MODIFY` or `CHANGE` | copies the table: add `ALGORITHM=INSTANT` or `INPLACE` to make it fail instead |
| both | `UPDATE`, `DELETE` | locks every row it changes until it ends: split it over several migrations |

For example: `migration 0044_country_not_null reads the whole of users under a lock: users has about 2.1M rows here`. The row count is the server's own estimate (`pg_class.reltuples`, MySQL's `TABLE_ROWS`), so a table never analysed has none and is not reported. Each environment's database is weighed by its own rows, so staging's small tables do not warn and production's large ones do. The statement is read outside strings and comments, so a word inside a string is not one.

---

## Staging first

One change should reach production only after it has reached staging. `after`, in the rule in `config.cue`, makes an environment wait for another:

```cue
rules: [{
	datasource:           "sql-orders"
	branch_map:           {develop: "staging", main: "production"}
	destination_template: "orders_{env}"
	after:                {production: "staging"}
}]
```

A sync of `production` first reads staging's history table. Whatever it would apply (each migration, each definition) has to be there with the **same sha256**. If something is missing, nothing runs and nothing is created:

```
waiting for staging: migration 0042_add_phone is not applied there yet
```

The value is an environment of this rule, or of the one other rule of the tenant that reads the same repository and file (staging on another server has its own datasource and its own rule). A name no rule has, or that two have, fails the sync with that said. `after` is refused at load when its key is not an environment of the rule, when an environment waits for itself or for one that waits for it, and on a rule that is not a database rule.

**A waiting sync ends `SUCCEEDED` with nothing written.** The environment is behind Git, so:

- **Needs attention** on the Home page lists it at once, with what staging lacks and the two ways out: bring the change to staging (merge it to staging's branch), or remove it from `after` in a reviewed pull request. It leaves the list when production syncs.
- The environment shows `waiting for staging` and an event, *Waiting*, is recorded once when the wait begins: the retries that find the same thing missing add none, and a wait for something else, or one that begins again after a sync went through, is a new event.
- It is released when the environment it waits for syncs successfully: the next Git poll pass syncs it. As a safety net the poll also tries a waiting head again after an hour. **The Git poll has to be on** (`GIT_POLL_INTERVAL` above `0`) for this.

An urgent fix for production: remove the entry from `after` in `config.cue` in a reviewed pull request. No command skips it.

The dry run says it too: `waiting for staging: …`.

---

## Compare two databases

**Compare with…**, a tab of the Environments panel of a database rule (it shows with two written environments or more), reads the databases of two environments and says what one holds that the other does not. The same answer comes from the API:

```text
GET /v1/ui/rules/{platform}/{name}/targets/{env}/compare?with_target={env}
```

Add `&with={platform}/{datasource}` when the other environment belongs to another rule (staging on another server). It needs permission to read both environments, reads both databases, and changes nothing.

It compares the two things varTrack knows about a database:

- **The history:** a migration or a definition that is in one and not the other, or has a different sha256, or came to be another way (`adopted`, `found`, `defined`).
- **The shape:** the tables, columns, indexes and constraints, read live, each object that differs. The history table itself is left out.

Each difference is a sentence in the drift report's words:

```text
migration 0042_add_phone is in staging and not in production
column users.phone is in staging and not in production
index orders_tmp is in production and not in staging
migration 0007_backfill differs: sha256 3fa1c2d9e0b4 in staging, sha256 91be07c4a2d8, adopted in production
```

The first 200 differences are listed, and the count says how many there are.

---

## Dry run

A dry run lists the migrations that would run and what would stop them, and changes nothing. It also says which migrations would be adopted (`adopt migrations 0001_init to 0002_orders`), which would be recorded as found (`record migration 0004_phone_index as found`), the [definitions](#definitions) it would make (`create view active_users`), and when a database is refused for holding tables and no history. Use **Dry run** in the web UI, or:

```bash
vt sync --revision main --rule sql-orders --env production --dry-run
```

**On a pull request,** the file of the branch can be checked against the real database before it is merged:

```bash
vt sync --file db/schema.yaml --rule sql-orders --env production --dry-run --wait
```

It only reads: it takes no lock and creates nothing, not even the history table. The step fails when the plan has a problem (an edited migration, a half-done step, a database that holds tables and no history). Run it once for each environment. A write of a local file is still refused: `vt sync --file` without `--dry-run` fails, because a change comes from Git.

---

## Drift

The history table is compared with the file: a migration in Git that the database has not run shows as out of sync.

A change made to a table **by hand** is not in the history. After each sync that applies something, the sink keeps the **shape** of the database in the `_fingerprint` row: its base tables, their columns (type, `NULL`, default), their indexes and their constraints. Views are not in it, nor are the tables an extension made. A sync that finds the database different from that shape names **each object**:

| Name | Reason |
|---|---|
| `users.nickname` | `column added outside varTrack` |
| `users.email` | `column changed outside varTrack: varchar(255) → text` |
| `orders_created` | `index dropped outside varTrack` |
| `users_phone` | `index is not valid` (a `CREATE INDEX CONCURRENTLY` that failed leaves one) |
| `orders.orders_user` | `constraint dropped outside varTrack` |
| `audit` | `table added outside varTrack` |

A report holds the first 50 objects and then says `and N more`. The web UI shows each as an *unmanaged* row of the rule's drift view, and `drift_ignore` matches these names: `drift_ignore: ["users.tmp_*"]` shows a table your application makes itself as *ignored*. A table that was added or dropped is one row, not one for each of its columns.

A table is only reported: `self_heal` acts on [definitions](#definitions) alone. The report stays until a new migration is applied, or until you delete the `_fingerprint` row and **Sync**.

A definition whose text in the database is not the one varTrack saw after making it shows as `active_users`, `view changed outside varTrack` (or `function changed outside varTrack`), and one that was dropped as `view was dropped outside varTrack`. A definition that is gone is made again at the next sync; one that was changed is put back with `self_heal`. The first sync after an upgrade from a version that kept only a hash stores the shape and reports nothing, since the old hash cannot be compared with it.

Set `schema_fingerprint: false` for a database whose tables something else also manages.

---

## What a rule may not set

A wrong config value is put right by the next sync. A dropped column is not, so the rule is refused, with the reason, when it sets `branch_as_env`, `file_path_map`, `pr_as_env`, `tag_as_env` or `variables_map`. A `@secret()` value in the file fails it: a migration is recorded, and compared, by its text. A repository's `vartrack.json` cannot change [which branch changes which database](../configuration/per-repo-overrides.md#rules-that-change-a-database).
