# The varTrack demo

A varTrack you can push to. One command starts the whole product: a Git server (Gitea), MongoDB, ZooKeeper, Redis, S3,
Vault, an OCI registry, an SSH target, Postgres, the gateway, the orchestrator, the watcher and the web UI. A `demo-seed` container then seeds it once:
a config repository with one file, `app-settings.yaml`, eight rules that read it (MongoDB twice, ZooKeeper, Redis twice, an SSH
file, S3 and an OCI registry), and a first sync of seven of them. The eighth is declared and **refused on purpose**: step 7 of the tour shows
why, and fixes it. Two more rules keep a database's structure in Git, and wait for their files until step 9; a third keeps config values
in a table of that Postgres, and waits for its file until step 10. Two more take over a Postgres database somebody built by hand (step 11)
and keep production behind staging (step 12).

It runs no test. The regression and the browser suite live in [`../e2e`](../e2e), which is a stack of its own: the two share no file.

## Requirements

- **Docker with Compose 2.20.0 or newer** (`docker compose version`). On Linux, install Docker's own packages or Docker Desktop for
  Linux: a distribution's `docker-compose` package is often the old Compose V1, which does not run this demo (`./run.sh` says so
  and stops). On Windows and macOS, Docker Desktop.
- **About 2 GiB of memory** for the containers (1.6 GiB measured with every service up, after the tour), more while the images build.
- **These ports free on the host:** 8080 (the web UI), 3000 (Gitea), 8000, 9090 and 9093 (the orchestrator), 5657 and 9092 (the
  gateway), 9091 (the watcher), 8200 (Vault), 9001 and 9002 (MinIO), 2222 (the SSH target). One that is taken stops that service from
  starting.
- **Nothing else to set up.** The demo writes only to Docker volumes, so nothing is left on your disk that only root can remove. The
  files it reads from this folder are mounted read-only with SELinux labels (`:ro,z`), so a host that enforces SELinux (Fedora, RHEL)
  can read them; that was run on Docker Desktop and on Ubuntu in CI, not on an SELinux host.

## Run it

```sh
cd demo
docker compose up        # or ./run.sh
```

The first start builds the images (2 to 4 minutes). It is ready when `demo-seed` exits and prints where to go.

**On a server, from your own machine.** Signing in uses `localhost` addresses (the UI at 8080, Gitea at 3000), so a browser on another
machine would be sent to itself. Forward the two ports and open the demo as if it ran on your own machine:

```sh
ssh -L 8080:localhost:8080 -L 3000:localhost:3000 you@the-server
```

| | |
|---|---|
| Web UI | <http://localhost:8080>: choose *Sign in with Gitea* |
| Gitea | <http://localhost:3000>: the config repository is `vartrack-demo/demo-configs` |

Four accounts exist, all with the password `VarTrack123`:

| Account | What they are |
|---|---|
| `demo-admin` | a varTrack administrator: sees and syncs every rule, and owns the repositories |
| `demo-writer` | can push to the config repository, except to its protected `main` branch |
| `demo-viewer` | can read the config repository: sees the rules, can dry-run, cannot sync |
| `demo-outsider` | can read none of it (the config repository is private): sees no rule |

Thirteen rules are declared in `config.cue`, eleven of them reading `main` into an environment called `default`. Eight read
`app-settings.yaml`. A datasource is a server, so the rules `gitea/mongo`, `gitea/mongo-file` and `gitea/mongo-schema` share
the one MongoDB datasource `mongo`, each with its own `update_strategy` and its own collection or database, and
`gitea/sql-shop`, `gitea/sql-config`, `gitea/sql-legacy` and `gitea/sql-orders` share the one `sql-shop` server:

| Rule | Writes to | Self-heal |
|---|---|---|
| `gitea/mongo` | MongoDB, collection `variables`: one document for the file, with its values nested | on |
| `gitea/mongo-file` | MongoDB, collection `files`: the file as it parsed, one document | off |
| `gitea/zookeeper` | ZooKeeper, one znode per key under `/demo/default` | on |
| `gitea/redis-hash` | Redis database 2, the hash `demo:redis-hash:default:vartrack` | off |
| `gitea/linux_server` | the SSH target: the file `/tmp/vartrack/default.env` | off |
| `gitea/s3` | S3 (MinIO): the object `configs/default/config.json` in the bucket `vartrack` | off |
| `gitea/oci-config` | an OCI registry: the artifact `registry:5000/vartrack/demo-config:default`, holding `config/app-settings.yaml` | off |
| `gitea/redis-string` | Redis database 3, one string per key | **refused** until step 7 |

The others read a database's structure:

| Rule | Reads | Writes to | Self-heal |
|---|---|---|---|
| `gitea/sql-shop` | `db/postgres.yaml` | the tables of the Postgres database `shop` | never |
| `gitea/sql-legacy` | `db/legacy.yaml` | the tables of the Postgres database `legacy`, which exists before varTrack (step 11) | never |
| `gitea/sql-orders` | `db/orders.yaml` | the tables of `orders_staging` (branch `develop`) and `orders_production` (branch `main`), production after staging (step 12) | never |
| `gitea/mongo-schema` | `db/mongo.yaml` | the indexes and validators of the MongoDB database `shop` | on |

`gitea/redis-string` is in `config.cue` and not in the tenant's `bundle.json` (the `schemas` repository), which says what each rule
reads: so it names no file to read, and the UI says so.

The watcher looks every 10 seconds and the UI re-reads a store after 2, so everything below shows within seconds.

## The tour

Thirteen short things to do. Each is something you do, then what you should see. The commands are for a shell in this folder
(`demo/`); a test runs every one of them on a fresh demo, so what is written here is what happens.

### 1. Sign in and look

Open <http://localhost:8080> and sign in with Gitea as `demo-admin` (Gitea asks for consent the first time). The *Rules* page
lists seven rules, each with its `default` environment in sync with Git, `gitea/redis-string` with a red *Refused* and the
reason (step 7 is about it), and five database rules that have nothing to sync until steps 9 to 12. Open one: *Environments* shows
the desired state in Git next to the current state in the store, and
*Keys* lists every key.

`gitea/oci-config` has no keys to list: its store is an artifact. Its sync note names the pushed digest (`pushed oci://registry:5000/vartrack/demo-config@sha256:...`), and the registry,
which the demo publishes on localhost, lists the tag: <http://localhost:5000/v2/vartrack/demo-config/tags/list> shows `default` and `default-` followed by twelve characters of the commit.

### 2. Change Git, and watch it sync

Open <http://localhost:3000/vartrack-demo/demo-configs/_edit/main/app-settings.yaml>, change `ttl_seconds` under `cache` from
`"300"` to `"310"`, and commit. The push reaches varTrack through the webhook the seed created on the config repository: one for the repository, which syncs every rule that reads it. On a rule's *Events* tab you
see *Push received* then *Synced*, and its *Keys* tab shows `cache.ttl_seconds` as `310`.

The same change from a shell, if you prefer:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/app-settings.yaml
FILE=$(curl -s -u demo-admin:VarTrack123 "$API")
SHA=$(echo "$FILE" | sed -n 's/.*"sha":"\([^"]*\)".*/\1/p' | head -1)
NEW=$(echo "$FILE" | sed -n 's/.*"content":"\([^"]*\)".*/\1/p' | base64 -d | sed 's/ttl_seconds: "300"/ttl_seconds: "310"/' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X PUT -H 'Content-Type: application/json' \
  -d "{\"message\":\"cache ttl 310\",\"content\":\"$NEW\",\"sha\":\"$SHA\"}" "$API" > /dev/null
```

See it in each store, one command per rule: the two MongoDB documents (`gitea/mongo` keeps the file's values nested in one
document, `gitea/mongo-file` keeps the file as it parsed), a znode, a Redis hash field, a line of the file on the SSH target, and
the object in S3, and the file inside the OCI artifact (the registry is published on localhost):

```sh tour
docker compose exec -T mongo mongosh vartrack --quiet --eval 'db.variables.findOne({_vt_env: "default"}).data.cache.ttl_seconds'
docker compose exec -T mongo mongosh vartrack --quiet --eval 'db.files.findOne({_vt_env: "default"}).data.cache.ttl_seconds'
docker compose exec -T zookeeper zkCli.sh -server localhost:2181 get /demo/default/cache/ttl_seconds
docker compose exec -T redis redis-cli -n 2 HGET demo:redis-hash:default:vartrack cache.ttl_seconds
docker compose exec -T linux-target grep ttl_seconds /tmp/vartrack/default.env
docker compose run --rm --no-deps -T --entrypoint aws minio-init --endpoint-url http://minio:9002 s3 cp s3://vartrack/configs/default/config.json -
curl -s -H 'Accept: application/vnd.oci.image.manifest.v1+json' http://localhost:5000/v2/vartrack/demo-config/manifests/default | sed -n 's/.*"layers":\[{"digest":"\([^"]*\)".*/\1/p' | xargs -I{} curl -s http://localhost:5000/v2/vartrack/demo-config/blobs/{} | tar -xzO config/app-settings.yaml | grep ttl_seconds
```

### 3. Drift, healed

Change the value in MongoDB behind varTrack's back, the way an incident edit or a script would:

```sh tour
docker compose exec -T mongo mongosh vartrack --quiet --eval 'db.variables.updateOne({_vt_env: "default", _vt_file: "app-settings.yaml"}, {$set: {"data.cache.ttl_seconds": "9999"}})'
```

`gitea/mongo` has self-heal on. Within the watcher's poll a sync you did not start runs (the *Tasks* page lists it as a
self-heal), the rule's *Events* tab shows *Healed*, and `ttl_seconds` is `310` again. Nobody pressed anything. If you had the
rule's page open while the value was wrong, you also saw *Drift detected*: that event is written when a page looks at the
environment while it is drifted, so a heal that finishes between two looks leaves only *Healed*.

### 4. Drift, not healed

`gitea/redis-hash` has self-heal off. Change its value the same way:

```sh tour
docker compose exec -T redis redis-cli -n 2 HSET demo:redis-hash:default:vartrack cache.ttl_seconds 9999
```

Its `default` environment now reads *Out of sync*, and its *Diff* shows `cache.ttl_seconds` as `9999` in the store against
`310` in Git. Nothing puts it right by itself: press *Sync default* and Git's value is written back.

### 5. Dry run

Make the drift again:

```sh tour
docker compose exec -T redis redis-cli -n 2 HSET demo:redis-hash:default:vartrack cache.ttl_seconds 9999
```

Press *Dry run default* on `gitea/redis-hash`. It lists what a sync would change (`cache.ttl_seconds`, `9999` to `310`) and
writes nothing: the store still holds `9999`. Press *Sync default* to put it right.

### 6. Prune

Remove the `debug_mode` line under `features` from `app-settings.yaml` (in the web editor, or here):

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/app-settings.yaml
FILE=$(curl -s -u demo-admin:VarTrack123 "$API")
SHA=$(echo "$FILE" | sed -n 's/.*"sha":"\([^"]*\)".*/\1/p' | head -1)
NEW=$(echo "$FILE" | sed -n 's/.*"content":"\([^"]*\)".*/\1/p' | base64 -d | sed '/debug_mode/d' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X PUT -H 'Content-Type: application/json' \
  -d "{\"message\":\"drop debug_mode\",\"content\":\"$NEW\",\"sha\":\"$SHA\"}" "$API" > /dev/null
```

The rules have `prune` on, so a key Git no longer holds is deleted from the store. `gitea/redis-hash`'s *Events* tab shows
*Keys pruned*, and the field is gone from the hash.

### 7. A refused rule

Back on the *Rules* page, `gitea/redis-string` is *Refused*, and says why: it names no environment and no file to read. A rule has
two halves. `config.cue` declares it (here: which Git platform, which store, which repository), and the tenant's `bundle.json`, in
the `vartrack-demo/schemas` repository, says what it reads (which file, from which branch, into which environment). The seed wrote
entries for seven rules, and none for `gitea/redis-string`.

Add its entry. In Gitea, open <http://localhost:3000/vartrack-demo/schemas/_edit/main/bundle.json>, add one more object like the
others with `"datasource": "redis-string"`, and commit; or from a shell:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/schemas/contents/bundle.json
FILE=$(curl -s -u demo-admin:VarTrack123 "$API")
SHA=$(echo "$FILE" | sed -n 's/.*"sha":"\([^"]*\)".*/\1/p' | head -1)
NEW=$({ echo "$FILE" | sed -n 's/.*"content":"\([^"]*\)".*/\1/p' | base64 -d | sed '$d'; printf '  ,{"platform":"gitea","datasource":"redis-string","repo_url":"http://gitea:3000/vartrack-demo/demo-configs.git","file_name":"app-settings.yaml","branch":"main","sync_mode":"SYNC_MODE_GIT_UPSERT_ALL","destination_template":"demo:redis-string:{env}","prune":true,"branch_map":{"main":"default"}}\n]\n'; } | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X PUT -H 'Content-Type: application/json' \
  -d "{\"message\":\"add the redis-string rule\",\"content\":\"$NEW\",\"sha\":\"$SHA\"}" "$API" > /dev/null
```

The push to the schema repository reaches varTrack through one more webhook the seed created, so the rule is read again at once. It
is no longer refused: `gitea/redis-string` has a `default` environment that is not synced yet. Press *Sync default*, and the file
is written to Redis as one string per key, in database 3 (a key's dots become underscores):

```sh tour
docker compose exec -T redis redis-cli -n 3 GET demo:redis-string:default:cache_ttl_seconds
```

### 8. As someone else

Sign out and sign in as `demo-viewer`: the rules are there, *Dry run* works, and *Sync* is disabled with the reason beside it.
Sign in as `demo-outsider`: the *Rules* page is empty, because that account can read none of the config repository.

### 9. A database's structure from Git

A file of numbered migrations is a Postgres database's tables; a file of indexes and validators is a MongoDB database's.
Push one of each:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/db
SQL=$(printf 'migrations:\n  "0001_init":\n    sql: CREATE TABLE users (id bigserial PRIMARY KEY, email varchar(255) NOT NULL UNIQUE);\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"users table\",\"content\":\"$SQL\"}" "$API/postgres.yaml" > /dev/null
MONGO=$(printf 'collections:\n  users:\n    indexes:\n      email_1: {keys: [{field: email, order: 1}], unique: true}\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"users index\",\"content\":\"$MONGO\"}" "$API/mongo.yaml" > /dev/null
```

Within a few seconds the migration has run, and is recorded so that it never runs again, and the collection has its unique index:

```sh tour
docker compose exec -T postgres psql -U vartrack -d shop -At -c "SELECT id FROM vartrack_schema_history WHERE id <> '_fingerprint'"
docker compose exec -T mongo mongosh shop --quiet --eval 'db.users.getIndexes().map(i => i.name).join()'
```

Drop the index by hand, as somebody might to get an import through. `gitea/mongo-schema` has self-heal on, so within the
watcher's poll it is there again:

```sh tour
docker compose exec -T mongo mongosh shop --quiet --eval 'db.users.dropIndex("email_1")'
```

The Postgres rule has no self-heal: a migration is never run twice. A change to a table is a new migration in the file
(`0002_add_phone`), one that was applied cannot be edited, and a `DROP` needs `destructive: true` beside it, and `removes` naming what it
drops, where a reviewer sees both.

### 10. Config values in a database table

A SQL datasource also keeps config values, a row for each key, in a table. `gitea/sql-config` reads `config/app.yaml`, which is not in
Git yet. Push it:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/config
CFG=$(printf 'database:\n  host: db.internal\n  port: 5432\ncache:\n  ttl_seconds: 300\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"config values\",\"content\":\"$CFG\"}" "$API/app.yaml" > /dev/null
```

Within a few seconds the table `vartrack_config` of the `shop` database holds one row for each key:

```sh tour
docker compose exec -T postgres psql -U vartrack -d shop -At -c "SELECT key, value FROM vartrack_config ORDER BY key"
```

Change a value in the table by hand, as someone with a console might:

```sh tour
docker compose exec -T postgres psql -U vartrack -d shop -c "UPDATE vartrack_config SET value = '9999' WHERE key = 'cache.ttl_seconds'"
```

The rule's `default` environment now reads *Out of sync*, and its *Keys* tab says the row was changed outside varTrack after varTrack
last wrote it, and when. Press *Sync default*: only that row is written back, and the other rows are left alone.

### 11. Take over a database that is already live

Somebody built the Postgres database `legacy` by hand before varTrack: it holds a `customers` table with three customers in it, and the
file of its structure was never written. `gitea/sql-legacy` is for it. Its entry in `config.cue` says which migration the database already
has, `adopt: {legacy: {through: "0001_customers", shape: "91cdbd…"}}`, and pins the shape that was looked at: a database that is not the
one that was reviewed is not taken over.

```sh tour
docker compose exec -T postgres psql -U vartrack -d legacy -At -c "SELECT count(*) FROM customers"
```

Push the file: the migration the database has, and a new one after it.

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/db
LEGACY=$(printf 'migrations:\n  "0001_customers":\n    sql: CREATE TABLE customers (id bigint PRIMARY KEY, name text NOT NULL, email text UNIQUE)\n    leaves: {tables: [customers], columns: [customers.id, customers.name, customers.email]}\n  "0002_add_phone":\n    sql: ALTER TABLE customers ADD COLUMN phone varchar(32)\n    leaves: {columns: [customers.phone]}\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"legacy customers\",\"content\":\"$LEGACY\"}" "$API/legacy.yaml" > /dev/null
```

Within a few seconds the first migration is recorded as **adopted**, which ran nothing, and the second one ran. The three customers are
still there:

```sh tour
docker compose exec -T postgres psql -U vartrack -d legacy -At -c "SELECT id, how FROM vartrack_schema_history WHERE id <> '_fingerprint' ORDER BY id"
docker compose exec -T postgres psql -U vartrack -d legacy -At -c "SELECT count(*) FROM customers"
```

Open the rule in the web UI and the *History* of its `legacy` environment: the database's own history is at the top, one row for each
migration, with how it came to be (*adopted*, *ran*), when, the commit, and how long it took.

### 12. Staging first

`gitea/sql-orders` has two environments: `staging` (the branch `develop`, the database `orders_staging`) and `production` (the branch
`main`, the database `orders_production`), and `production` takes a change only after `staging` has it. Push the file to `main`,
and not to `develop` yet:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/db
ORDERS=$(printf 'migrations:\n  "0001_orders":\n    sql: CREATE TABLE orders (id bigserial PRIMARY KEY, total numeric(10,2) NOT NULL)\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"orders\",\"content\":\"$ORDERS\"}" "$API/orders.yaml" > /dev/null
```

The sync ends without an error and writes nothing: `orders_production` has no table yet, and the *Rules* page lists the environment under
*Needs attention* with `waiting for staging: migration 0001_orders is not applied there yet`. Now push the same file to `develop`:

```sh tour
API=http://localhost:3000/api/v1/repos/vartrack-demo/demo-configs/contents/db
ORDERS=$(printf 'migrations:\n  "0001_orders":\n    sql: CREATE TABLE orders (id bigserial PRIMARY KEY, total numeric(10,2) NOT NULL)\n' | base64 | tr -d '\n')
curl -s -u demo-admin:VarTrack123 -X POST -H 'Content-Type: application/json' \
  -d "{\"message\":\"orders\",\"branch\":\"develop\",\"content\":\"$ORDERS\"}" "$API/orders.yaml" > /dev/null
```

`staging` runs the migration within seconds. `production` follows by itself at the next Git poll (the demo polls every 30 seconds), with
nobody pushing to it:

```sh tour
docker compose exec -T postgres psql -U vartrack -d orders_staging -At -c "SELECT id FROM vartrack_schema_history WHERE id <> '_fingerprint'"
docker compose exec -T postgres psql -U vartrack -d orders_production -At -c "SELECT id FROM vartrack_schema_history WHERE id <> '_fingerprint'"
```

### 13. Start over

```sh
docker compose down -v
```

`docker compose down` alone stops the demo and keeps its data: the next start finds it seeded and leaves what you pushed.
`down -v` removes the data too, and the next start seeds again from nothing (`./run.sh reset` does the same). A demo started before
steps 11 and 12 existed has no `legacy` database: Postgres makes it, with the two for `orders`, from `postgres/init.sql` only when its
data is new, so run `./run.sh reset` once.

## More

- **More sinks, two Git servers, Kubernetes.** `docker-compose.live.yml` adds ConfigMaps and Helm releases on k3s,
  Argo CD deploying what varTrack commits, a second Gitea with a payments team, and a seeder that fills every sink. See
  [The full demo](../docs/guides/full-demo.md).
- **Traces, metrics, logs.** `docker compose -f docker-compose.yml -f docker-compose.observability.yml up` adds Jaeger,
  Prometheus, Grafana, Elasticsearch and Kibana.
- **The tests.** `../e2e` has its own stack, with the regression's runner; `../ui/e2e` is the browser suite, which runs on that
  one. The tour above is run by `ui/e2e/tour/demo-tour.spec.ts`, which reads this file.
