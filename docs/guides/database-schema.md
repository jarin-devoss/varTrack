# A database's schema from Git

Keep a database's structure in a repository, review changes to it in pull requests, and let a merge apply them.

| Database | What the file holds | Reference |
|---|---|---|
| Postgres, MySQL 8 | numbered migrations | [SQL sink](../sinks/sql.md) |
| MongoDB | collections with their indexes and validators, and data migrations | [MongoDB, `STRATEGY_SCHEMA`](../sinks/mongodb.md#strategy_schema-indexes-validators-and-data-migrations) |

---

## 1. Declare the datasource and the rule

In `config.cue`, one datasource for each database server, and one rule for all its environments. The rule says it keeps a structure, not values:

```cue
datasources: [
  {sql: {tag: "orders", engine: "postgres", host: "db.example.com", database: "postgres", username: "vartrack", password: "secret"}},
]
```

```cue
rules: [
  {platform: "github", datasource: "sql-orders", repositories: ["acme/orders"],
   update_strategy: "STRATEGY_SCHEMA", file_name: "db/schema.yaml",
   branch_map: {develop: "staging", main: "production"},
   destination_template: "orders_{env}", schema_shape: "nested"},
]
```

`destination_template` names the **database** each environment changes: `develop` changes `orders_staging` and `main` changes `orders_production`, and both have to exist. Staging on another server is another datasource and another rule.

**Name each branch in `branch_map`.** `branch_map` is the only way to say which branch changes a database: `branch_as_env` and `file_path_map` are refused, because with either one a push to any branch would change it.

Give the database user rights only on the databases these rules may change.

## 2. Add the schema that checks the files

A file that no CUE schema checks is refused. Copy the one on the [SQL page](../sinks/sql.md#the-schema) or the [MongoDB page](../sinks/mongodb.md#the-schema-file) into the schema repository, named after your file (`schema.yaml.cue`), and tighten it as your team likes.

## 3. Write the file

```yaml
migrations:
  "0001_init":
    sql: CREATE TABLE users (id bigserial PRIMARY KEY, email varchar(255) NOT NULL UNIQUE);
```

A change is always a **new** migration. One that was applied cannot be edited: the sync fails and runs nothing.

## 4. Review it

A pull request never changes a database. Check the file in CI:

```bash
vt validate --file db/schema.yaml --rule sql-orders
```

To see what a sync would run, use **Dry run** in the web UI, or `vt sync --revision <branch> --rule … --env … --dry-run`.

## 5. Merge

The push syncs the rule. The *Rules* page shows the result, and a failed migration says which one stopped and why. An environment's **History** view lists, under *In the database*, each step the database holds and how it came to be: *Ran* by varTrack, *Found done* (already there when varTrack came to run it), *Adopted* with the database, or *Made* (a definition). Fix it with a new commit; the failed commit is not retried on its own.

`vt sync --file` is refused for these rules, except with `--dry-run`. `vt sync --revision` applies the file of another branch or tag, and needs the same push access to the environment's branch that merging does.

**Check the pull request first.** Run `vt sync --file db/schema.yaml --rule sql-orders --env production --dry-run --wait` in CI, once for each environment. It reads the real database and reports what would run, what would be found already done, and what would stop: nothing is created or locked.

For a MongoDB rule it also counts the values a new unique index would meet twice in the documents already there, and stops the sync before any step runs if some repeat (counts only, never the values). See [Repeats under a unique index](../sinks/mongodb.md#strategy_schema-indexes-validators-and-data-migrations).

---

## Take over a database that is already live

The first sync of a database that already holds tables is refused, and changes nothing. That is the point: varTrack does not run `CREATE TABLE users` on a database that has a `users` table, and it does not guess which migrations the database already has.

1. Write the migrations for the structure the database has, in a file, as if you were building it. Say what each one **leaves**: `leaves: {tables: [users], columns: [users.id, users.email]}`. The sink checks that against the live database, so a migration that does not describe it is found before anything is recorded.
2. Merge the file. The sync is refused and says how many tables the database holds, and the **shape** to pin: `shape: "4f1c9a…"`.
3. In `config.cue`, in a pull request an operator reviews, add `adopt` to the rule, naming the environment, the last migration the database already has, and that shape:

   ```cue
   adopt: {production: {through: "0002_create_orders", shape: "4f1c9a6e2b7d03a18c5e9f4b6d2a7c1e0b3f58a9d4c6e7120a3b5c8d9e1f2a4b"}}
   ```

4. The next sync records the migrations up to `through` as adopted, and runs the ones after it. From then on the database is an ordinary one, and `adopt` can be removed.

The shape pins one database. If someone changes a column between the review and the sync, the sync is refused and says what the shape is now. See [Taking over a live database](../sinks/sql.md#taking-over-a-live-database).

---

## Send a change through staging first

Add `after` to the rule, in `config.cue`:

```cue
after: {production: "staging"}
```

A push to `main` then waits until staging's history has what it would apply. The Home page lists production under *Needs attention* with what staging lacks (`waiting for staging: migration 0042_add_phone is not applied there yet`), and production follows on its own when the change has reached staging: merge it to `develop`. A fix that cannot wait removes the entry from `after` in a reviewed pull request. See [Staging first](../sinks/sql.md#staging-first).

---

## Change the schema one release ahead

varTrack does not make your application wait for its schema rule. The application must not need the new schema before it has been applied, and the old version of it must still work after. To rename a column, spread it over three releases:

| Release | Migration | Application |
|---|---|---|
| 1 (expand) | add the new column | writes both, reads the old one |
| 2 | copy the old values to the new column | reads the new one |
| 3 (contract) | drop the old column, with `destructive: true` and `removes: {columns: [users.old_name]}` | writes the new one only |

On a large table, copy in several migrations: one migration has to finish within `statement_timeout`.

---

## What is stricter than for config files

| | |
|---|---|
| A schema check | always on, and has to pass |
| Which branch | only `branch_map` says (`branch_as_env`, `file_path_map` are refused) |
| Pull requests and tags | never change a database (`pr_as_env`, `tag_as_env` are refused) |
| `variables_map` | refused: the file is applied as written |
| `@secret()` | refused in these files |
| `vartrack.json` | cannot change [which branch changes which database, or how it is checked](../configuration/per-repo-overrides.md#rules-that-change-a-database) |
| `vt sync --file` | refused, except as a dry run |
