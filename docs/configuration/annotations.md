# CUE Schema Annotations

varTrack supports three custom annotations in CUE schema files: `@secret()`, `@logger()` and `@bson()`. They are declared on fields in your schema, not in your config files.

---

## `@secret()`

Marks a field whose value is a Vault path at ETL time instead of a real value. Before writing to any sink, the orchestrator reads the schema, finds every `@secret`-annotated field, fetches the real value from Vault, and injects it in-place.

### Syntax

```cue notest
// default secret manager
"db.password": string @secret()

// named secret manager (matches secret_managers[].vault tag in the bundle)
"api_key": string @secret(ref="other-vault")
```

### Config file side

In the actual config file being synced (YAML, JSON, TOML, etc.) the field value is the Vault path:

```yaml
# configs/app.yaml
database:
  password: "@secret(secret/myapp/db#password)"

auth:
  jwt_secret: "@secret(secret/myapp/auth#jwt_secret)"
```

The format is `@secret(mount/path#field)` — mount path + `#` + field name inside the Vault secret.

The reference may sit **inside** the value. An HCL string keeps its quotes, so `password = "@secret(secret/myapp/db#password)"` is the value `"@secret(...)"` with them: only the reference is replaced, and the quotes stay (`password = "the-secret"`), so the file still parses as HCL. The same goes for a reference inside other text (`postgres://app:@secret(secret/myapp/db#password)@db/app`). A value that holds **two** references is refused, naming the field: a field holds one secret.

### What happens at ETL time

```
1. Parse schema → find @secret-annotated fields
2. For each field present in flat_data:
   a. Determine secret manager: ref= or "default"
   b. Fetch value from Vault: the path and field from "@secret(mount/path#field)"
      (the manager's mount point may lead the path)
   c. Replace flat_data[field] with the real value
3. Write to sink — Vault value arrives, not the path string
```

### In a nested schema

With [`schema_shape: "nested"`](schema-registry.md#nested-schemas) a field's key is where it sits, so the annotation goes on a field **spelled out from the top of the schema**:

```cue schema nested
#Database: {
	host:     string & !=""
	password: string & !=""
}

database: #Database
database: password: _ @secret() @logger()
```

```yaml data
database:
  host: db.internal
  password: "@secret(secret/myapp/db#password)"
```

A secret needs a fixed path, so `@secret()` is refused (the file fails, with or without `strict_validation`) inside a definition, a pattern (`[string]: …`), a list, a condition or a loop, on a struct, and when a field would get it through a reference to another field. `@logger()` in those places logs nothing. The vault key is the file's own name (`database.password`), even when [`variables_map`](rule-options.md#variables_map) renames the key afterwards; in a flat schema it is the renamed one, so check it when you switch a rule.

### Dry-run behaviour

In dry-run mode, `@secret` fields are **masked as `***`** in the report. The real value is fetched from Vault but never returned to the caller.

### Bundle wiring

The `ref=` value must match the `tag` of a secret manager declared in the bundle:

```cue
bundle: {
  secret_managers: [
    {
      vault: {
        tag:         "default"   // matched by @secret()
        endpoint:    "https://vault.mycompany.com"
        mount_point: "secret"
        kv_version:  2
        token_auth: { token: "hvs.xxxx" }
      }
    },
    {
      vault: {
        tag:         "other-vault"   // matched by @secret(ref="other-vault")
        endpoint:    "https://vault2.mycompany.com"
        mount_point: "secret"
        kv_version:  2
        token_auth: { token: "hvs.yyyy" }
      }
    },
  ]
}
```

`@secret()` without `ref=` uses the rule's `secret_manager` when it names one, else the entry tagged `default`, else the bundle's only one. Secret managers are declared in `config.cue`'s [`secret_managers`](bundle.md#secret_managers) only; a rule's own `secrets` block was removed. A field whose value is not in the `@secret(path#field)` form is read at the manager's `path_prefix`, under the field's own name.

---

## `@logger()`

Marks a field for **structured change logging**. Every time a value changes between ETL runs, the orchestrator emits an INFO log entry showing the field name, old value, new value, datasource, and environment.

### Syntax

```cue notest
app_port:      int    @logger()
database.host: string @logger()
```

### Log output

When a non-secret field changes:

```
field changed  datasource=mongo  env=production  field=app_port
               from=8080  to=9090  file=configs/app.yaml
```

When a field is written for the first time (no old value):

```
field changed  datasource=mongo  env=production  field=database.host
               to="db.prod.internal"  file=configs/app.yaml
```

### Combining with `@secret()`

You can annotate a field with both. The change is logged but the values are **never revealed** — only `changed=true` is recorded:

```cue notest
"database.password": string @secret() @logger()
```

```
field changed  datasource=mongo  env=production  field=database.password
               changed=true  file=configs/app.yaml
```

---

## Full schema example

```cue schema
// app.yaml.cue at the root of the schema repo — checks every file named app.yaml
"app.port":          int & >=1024 & <=65535   @logger()
"log.level":         "debug" | "info" | "warn" | "error"
"database.host":     string & !=""            @logger()
"database.port":     int & >0                 @logger()
"database.password": string & !=""            @secret() @logger()
"api.secret_key":    string & !=""            @secret()
"max_connections"?:  int & >=1
```

A file it passes:

```yaml data
app:
  port: 8080
log:
  level: info
database:
  host: db.internal
  port: 5432
  password: "@secret(secret/myapp/db#password)"
api:
  secret_key: "@secret(secret/myapp/api#secret_key)"
max_connections: 50
```

and one it refuses, with the key and the value as written:

```yaml data fails
# expect: app.port = "80" in app.yaml
app:
  port: 80
log:
  level: info
database:
  host: db.internal
  port: 5432
  password: "@secret(secret/myapp/db#password)"
api:
  secret_key: "@secret(secret/myapp/api#secret_key)"
```

The fields are at the top level, not inside a `#Definition` — `cue vet` checks the data only against top-level fields, so a schema written inside `#Config: { … }` checks nothing. A value is checked as the file wrote it, so `int`, `bool` and ranges work, and `"8080"` in quotes passes `int` too; see [Numbers and booleans](schema-registry.md#numbers-and-booleans).

Register the schema in your bundle:

```cue
bundle: {
  schema_registry: {
    platform: "github"
    repo:     "my-org/schemas"
    branch:   "main"
  }
  // ...
}
```

varTrack fetches the schema from Git, runs `cue vet` to validate the payload, then processes `@secret` and `@logger` annotations before writing to any sink.

---

## `@bson()`

Names the MongoDB type of a field in a schema that becomes a collection's validator ([A collection's schema](../sinks/mongodb.md#a-collections-schema)). Plain CUE has no date or ObjectId, and a document written by a driver has them.

```cue notest
created_at?: string @bson(date)
owner?:      string @bson(objectId)
```

The names are `date`, `objectId`, `decimal`, `long` and `timestamp`. It sets the field's `bsonType` and nothing else; the rest of the field's constraints still apply. It has no effect on a schema that checks a config file.
