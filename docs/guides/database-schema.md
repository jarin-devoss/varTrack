# A database's schema from Git

Keep a database's structure in a repository, review changes to it in pull requests, and let a merge apply them.

| Database | What the file holds | Reference |
|---|---|---|
| Postgres, MySQL 8 | numbered migrations | [SQL sink](../sinks/sql.md) |
| MongoDB | collections with their indexes and validators, and data migrations | [MongoDB, `STRATEGY_SCHEMA`](../sinks/mongodb.md#strategy_schema-indexes-validators-and-data-migrations) |

---

## 1. Declare the datasource and the rule

In `config.cue`, one datasource for each database server, and one rule for each:

```cue
datasources: [
  {sql: {tag: "orders-staging", engine: "postgres", host: "staging-db.example.com", database: "orders", username: "vartrack", password: "secret"}},
  {sql: {tag: "orders-prod", engine: "postgres", host: "db.example.com", database: "orders", username: "vartrack", password: "secret"}},
]
```

```cue
rules: [
  {platform: "github", datasource: "sql-orders-staging", repositories: ["acme/orders"],
   file_name: "db/schema.yaml", branch_map: {develop: "staging"}, schema_shape: "nested"},
  {platform: "github", datasource: "sql-orders-prod", repositories: ["acme/orders"],
   file_name: "db/schema.yaml", branch_map: {main: "production"}, schema_shape: "nested"},
]
```

**Name each branch in `branch_map`, one database for each rule.** A SQL datasource is one database, so a rule that maps two branches changes that database from both. `branch_map` is the only way to say which branch changes a database: `branch_as_env` and `file_path_map` are refused, because with either one a push to any branch would change it.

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
vt validate --file db/schema.yaml --datasource sql-orders-prod
```

To see what a sync would run, use **Dry run** in the web UI, or `vt sync --revision <branch> --datasource … --env … --dry-run`.

## 5. Merge

The push syncs the rule. The *Rules* page shows the result, and a failed migration says which one stopped and why. Fix it with a new commit; the failed commit is not retried on its own.

`vt sync --file` is refused for these rules. `vt sync --revision` applies the file of another branch or tag, and needs the same push access to the environment's branch that merging does.

---

## Change the schema one release ahead

varTrack does not make your application wait for its schema rule. The application must not need the new schema before it has been applied, and the old version of it must still work after. To rename a column, spread it over three releases:

| Release | Migration | Application |
|---|---|---|
| 1 (expand) | add the new column | writes both, reads the old one |
| 2 | copy the old values to the new column | reads the new one |
| 3 (contract) | drop the old column, with `destructive: true` | writes the new one only |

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
| `vt sync --file` | refused |
