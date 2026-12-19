// VarTrack E2E demo bundle.
// Gitea as the git platform, MongoDB + ZooKeeper as sinks.
//
// The rules here are the first layer; schemas/bundle.json (tenant "demo")
// lays its rules over them — file, branch and sync settings — and the
// datasources' connection settings come from this file only.
bundle: {
	platforms: [
		{
			// The demo's Gitea, declared as what it is: a platform's type decides how its API is called,
			// so `vt` identifies a Gitea token against it, and its webhooks carry X-Gitea-Event.
			gitea: {
				endpoint:          "http://gitea:3000"
				protocol:          "http"
				token:             "demo-admin-token"
				org_name:          "vartrack-demo"
				insecure_skip_verify: true
				timeout:           "30s"
				max_retries:       3
				event_type_header: "X-Gitea-Event"
				push_event_name:   "push"
				pr_event_name:     "pull_request"
			}
		},
	]

	// The MongoDB datasources store a file as ONE document per environment (STRATEGY_DOCUMENT, the default): the config nested
	// under `data`, with its types and arrays. `mongo-kv` is the one that stores one document per KEY (STRATEGY_KEY_VALUE, a
	// `key` and a string `value`): the shape that keeps single keys, so it is the one prune and per-key drift apply to.
	// `mongo-document` is the document shape with its own collection, and `mongo-file` stores the file as it parsed.
	datasources: [
		{
			mongo: {
				tag:                            ""
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "variables"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_DOCUMENT"
			}
		},
		{
			zookeeper: {
				tag:             ""
				hosts:           ["zookeeper:2181"]
				session_timeout: "10s"
			}
		},
		{
			// Primary MongoDB sink — document strategy, collection: primary_vars.
			mongo: {
				tag:                            "primary"
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "primary_vars"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_DOCUMENT"
			}
		},
		{
			// Per-key MongoDB sink — key-value strategy, collection: kv_vars (one document per key).
			mongo: {
				tag:                            "kv"
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "kv_vars"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_KEY_VALUE"
			}
		},
		{
			// DR MongoDB sink — same instance, document strategy, separate collection: dr_vars.
			mongo: {
				tag:                            "dr"
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "dr_vars"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_DOCUMENT"
			}
		},
		{
			// Document-strategy MongoDB sink — one MongoDB document per synced file, always nested.
			mongo: {
				tag:                            "document"
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "documents"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_DOCUMENT"
			}
		},
		{
			// File-strategy MongoDB sink — one MongoDB document per synced file, the file as it parsed.
			mongo: {
				tag:                            "file"
				endpoint:                       "mongodb://mongo:27017"
				host:                           "mongo"
				port:                           27017
				database:                       "vartrack"
				collection:                     "files"
				env_as_collection:              false
				auth_source:                    "admin"
				ssl:                            false
				ssl_allow_invalid_certificates: false
				buffer_size:                    100
				max_pool_size:                  5
				connect_timeout_ms:             5000
				update_strategy:                "STRATEGY_FILE"
			}
		},
		{
			// Redis sink for the HASH suites: one hash per environment, database 2.
			redis: {
				tag:            "hash"
				hosts:          ["redis:6379"]
				database:       2
				data_structure: "HASH"
			}
		},
		{
			// Redis sink for the STRING suite: one string per key, database 3.
			redis: {
				tag:            "string"
				hosts:          ["redis:6379"]
				database:       3
				data_structure: "STRING"
			}
		},
		{
			// SSH file sink: the rule's destination_template names the file.
			linux_server: {
				tag:            ""
				host:           "linux-target"
				port:           22
				username:       "vartrack"
				password:       "VarTrack123"
				base_directory: "/tmp/vartrack"
				file_paths:     ["app.env"]
				// The target is a throwaway container with a host key generated at every
				// start; strict checking (the default) would refuse it. accept-new
				// records the key in a file outside any volume, so the next stack
				// (new key) starts clean.
				host_key_verification: "accept-new"
				known_hosts_file:      "/tmp/vt_known_hosts"
			}
		},
		{
			// S3-compatible store (RustFS, which keeps the name "minio").
			s3: {
				tag:               ""
				endpoint:          "http://minio:9002"
				region:            "us-east-1"
				bucket:            "vartrack"
				access_key_id:     "minioadmin"
				secret_access_key: "minioadmin"
				force_path_style:  true
			}
		},
		{
			// S3 with the FILE strategy (suite 26): the object is the file itself, in its own format.
			s3: {
				tag:               "file"
				endpoint:          "http://minio:9002"
				region:            "us-east-1"
				bucket:            "vartrack"
				access_key_id:     "minioadmin"
				secret_access_key: "minioadmin"
				force_path_style:  true
				update_strategy:   "STRATEGY_FILE"
			}
		},
		{
			// SSH file sink with the FILE strategy (suite 26): the file at the rule's path, in its own format.
			linux_server: {
				tag:                   "file"
				host:                  "linux-target"
				port:                  22
				username:              "vartrack"
				password:              "VarTrack123"
				base_directory:        "/tmp/vartrack"
				file_paths:            ["app.env"]
				create_directories:    true
				update_strategy:       "STRATEGY_FILE"
				host_key_verification: "accept-new"
				known_hosts_file:      "/tmp/vt_known_hosts"
			}
		},
		{
			// The git sink (suite 28): commits to vartrack-demo/deploy, which no rule reads. Its token is one the seed
			// creates in Gitea; plain http is for this stack's Gitea only.
			git: {
				tag:                  "deploy"
				url:                  "http://gitea:3000/vartrack-demo/deploy.git"
				branch:               "main"
				base_path:            "apps"
				token:                {file: "/demo-state/git-sink/token"}
				insecure_skip_verify: true
			}
		},
		{
			// The oci sink (suite 32): pushes to this stack's registry, which asks for a password. Plain http is for this
			// stack's registry only. The tag is the environment's name (tag_template's default).
			oci: {
				tag:        "config"
				repository: "registry:5000/vartrack/e2e-config"
				username:   "vartrack"
				password:   "VarTrack123"
				insecure:   true
			}
		},
		{
			// Suite 31: database schemas from Git. A sql datasource is a server; the rule's destination_template names the
			// database of each environment (sql-pg), or the datasource's `database` is the one it changes (sql-mysql).
			sql: {
				tag:      "pg"
				engine:   "postgres"
				host:     "postgres"
				database: "e2e_schema"
				username: "vartrack"
				password: "VarTrack123"
				update_strategy: "STRATEGY_SCHEMA"
			}
		},
		{
			sql: {
				tag:      "mysql"
				engine:   "mysql"
				host:     "mysql"
				database: "e2e_schema"
				username: "vartrack"
				password: "VarTrack123"
				update_strategy: "STRATEGY_SCHEMA"
			}
		},
		{
			// Suite 33: config values as rows, a row for each key. A sync that changes something notifies the channel.
			sql: {
				tag:      "config"
				engine:   "postgres"
				host:     "postgres"
				database: "e2e_schema"
				username: "vartrack"
				password: "VarTrack123"
				notify_channel: "e2e_config"
			}
		},
		{
			// Suite 33: config values as rows, a row for each file.
			sql: {
				tag:      "config-file"
				engine:   "mysql"
				host:     "mysql"
				database: "e2e_schema"
				username: "vartrack"
				password: "VarTrack123"
				table:    "e2e_config_file"
				update_strategy: "STRATEGY_FILE"
			}
		},
		{
			// The file says which indexes and validators the database has; the rule names the database.
			mongo: {
				tag:             "schema"
				endpoint:        "mongodb://mongo:27017"
				update_strategy: "STRATEGY_SCHEMA"
			}
		},
		{
			// Celery broker + gateway nonce store + watcher state store.
			// DB 0 is used for tasks and ephemeral state.
			redis: {
				tag:      "broker"
				hosts:    ["redis:6379"]
				database: 0
			}
		},
		{
			// Celery result backend uses a separate DB to avoid key collisions
			// with task queue entries.
			redis: {
				tag:      "results"
				hosts:    ["redis:6379"]
				database: 1
			}
		},
	]

	// Vault, for the @secret() fields of the CUE schema (database.password and
	// api.secret_key). A field the config file leaves as a plain value is read at
	// path_prefix, under the field's own name. Rules name no Vault of their own.
	secret_managers: [
		{
			vault: {
				endpoint:    "http://vault:8200"
				mount_point: "secret"
				kv_version:  2
				path_prefix: "vartrack/configs"
				token_auth: {token: "root"}
			}
		},
	]

	rules: [
		{
			platform:   "gitea"
			datasource: "mongo"
			repositories: ["vartrack-demo/demo-configs"]
			self_heal:    true
		},
		{
			platform:   "gitea"
			datasource: "zookeeper"
			repositories: ["vartrack-demo/demo-configs"]
			self_heal:    true
		},
		{
			platform:   "gitea"
			datasource: "mongo-document"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "mongo-file"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "redis-hash"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "redis-string"
			repositories: ["vartrack-demo/demo-configs"]
			// The gateway judges a CLI call (the Playground, vt sync) by this rule alone: it names the two branches the
			// rule reads as environments. (The browser suite's tenant bundle.json also sets branch_as_env; the two agree.)
			branch_map: {develop: "develop", main: "main"}
		},
		{
			platform:   "gitea"
			datasource: "linux_server"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "s3"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "s3-file"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "linux_server-file"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "mongo-primary"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "mongo-kv"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "mongo-dr"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			// Suite 28's rule: branches and environments of its own, so no other suite and no browser test feeds it.
			platform:             "gitea"
			datasource:           "git-deploy"
			repositories: ["vartrack-demo/demo-configs"]
			file_name:            "e2e-git/settings.yaml"
			branch_map: {"e2e-git-live": "e2e-live", "e2e-git-next": "e2e-next"}
			destination_template: "checkout/{env}"
		},
		{
			// Suite 32's rule: branches and environments of its own, like suite 28's.
			platform:             "gitea"
			datasource:           "oci-config"
			repositories: ["vartrack-demo/demo-configs"]
			file_name:            "e2e-oci/settings.yaml"
			branch_map: {"e2e-oci-live": "e2e-live", "e2e-oci-next": "e2e-next"}
			destination_template: "checkout/{env}"
		},
		// Suite 31's rules: a branch of their own, which no other suite pushes to.
		{
			platform:   "gitea"
			datasource: "sql-pg"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "e2e-db/postgres.yaml"
			// `held` is a live database the rule has not been told about; `taken` is one it has: both were built by hand
			// with the same table, so both have the shape adopt pins.
			branch_map: {"e2e-db": "live", "e2e-db-next": "next", "e2e-db-held": "held", "e2e-db-taken": "taken"}
			destination_template: "e2e_schema_{env}"
			adopt: {taken: {through: "0001_init", shape: "93384d4ff73ddb3a7adc94ed421e0869b9368f83130224e6669b2e07acc08e96"}}
			schema_shape:      "nested"
			strict_validation: true
			schema_map: [{match: "e2e-db/postgres.yaml", schema: "db/sql-schema.cue"}]
		},
		{
			platform:   "gitea"
			datasource: "sql-mysql"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "e2e-db/mysql.yaml"
			branch_map: {"e2e-db": "live"}
			schema_shape:      "nested"
			strict_validation: true
			schema_map: [{match: "e2e-db/mysql.yaml", schema: "db/sql-schema.cue"}]
		},
		// Suite 33's rules: branches of their own. The table of an environment is named by the template.
		{
			platform:   "gitea"
			datasource: "sql-config"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "e2e-sql/config.yaml"
			branch_map: {"e2e-sqlcfg": "live", "e2e-sqlcfg-next": "next"}
			destination_template: "e2e_config_{env}"
			schema_shape: "nested"
			schema_map: [{match: "e2e-sql/**", schema: "sql/config.cue"}]
			prune: true
		},
		{
			platform:   "gitea"
			datasource: "sql-config-file"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "e2e-sql/file.yaml"
			branch_map: {"e2e-sqlfile": "live"}
			schema_shape: "nested"
			schema_map: [{match: "e2e-sql/**", schema: "sql/config.cue"}]
			prune: true
		},
		{
			platform:   "gitea"
			datasource: "mongo-schema"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "e2e-db/mongo.yaml"
			branch_map: {"e2e-db": "live"}
			destination_template: "e2e_schema_{env}"
			schema_shape:      "nested"
			strict_validation: true
			self_heal:         true
			schema_map: [{match: "e2e-db/mongo.yaml", schema: "db/mongo-schema.cue"}]
		},
	]

	// ── Infrastructure wiring ────────────────────────────────────────────────
	// Each value is the datasource name ({type}-{tag}) that plays that role.
	// Matches the dedicated fields in bundle.proto (fields 10–12).
	celery_broker_datasource:  "redis-broker"
	celery_backend_datasource: "redis-results"
	gateway_nonce_datasource:  "redis-broker"

	global_tags: {
		team:        "platform"
		environment: "demo"
	}

	// How each orchestrator worker runs: syncs it runs at once, and when a pool process is replaced.
	// Defaults: the worker's environment (VARTRACK_WORKER_*) and its command line override them.
	workers: {
		concurrency:         4
		max_tasks_per_child: 200
	}

	// A datasource takes no more syncs at once than it is given, across all workers. mongo-kv is no other suite's
	// datasource: suite 27 holds its one slot to see a sync wait, and sends five at once to see them go one at a time.
	sync_limits: [{
		name:        "e2e-mongo-kv"
		datasources: ["mongo-kv"]
		max_at_once: 1
	}]

	// The demo's one tenant, declared by the operator. A push is its own when it comes from
	// one of its repositories; a push to its schema repository refreshes it. A request can
	// name a tenant but never makes one.
	tenants: [{
		name:         "demo"
		repositories: ["vartrack-demo/*"]
		schema_repo: {
			platform: "gitea"
			repo:     "vartrack-demo/schemas"
			branch:   "main"
		}
	}]

	// Web UI sign-in with Gitea. The OAuth application is registered by the demo (init/ui_sign_in.py), which writes its
	// client id and secret where the services read them. The browser reaches the UI on :8080 and Gitea on :3000.
	ui: {
		public_url: "http://localhost:8080"
		auth: {
			providers: [{
				platform:      "gitea"
				client_id:     {file: "/demo-state/ui-sign-in/gitea-client-id"}
				client_secret: {file: "/demo-state/ui-sign-in/gitea-client-secret"}
				browser_url:   "http://localhost:3000"
			}]
			admins: ["gitea:demo-admin"]
		}
	}

	// CLI API (vt, the web UI's Playground): callers use their own Gitea
	// token, and may do what it may do in the rule's repositories; the
	// example OPA policy adds: writers never sync production or
	// configs/secrets/*.
	auth: {
		opa: {
			policy_file: "/app/policies/vartrack_authz.rego"
		}
	}
}
