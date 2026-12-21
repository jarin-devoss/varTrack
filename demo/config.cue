// varTrack demo bundle.
// Gitea as the git platform; MongoDB (two rules), ZooKeeper, Redis, an SSH file, S3 and an OCI registry as sinks. Every rule syncs but
// redis-string, which is left out of the tenant's bundle.json on purpose, so that the UI shows a refused rule (step 7 of
// the tour in README.md fixes it).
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
	// under `data`, with its types and arrays. `mongo-file` stores the file as it parsed, in a collection of its own.
	datasources: [
		{
			// A SQL database whose tables are kept in Git (step 9 of the tour). One datasource is one database.
			sql: {
				tag:      "shop"
				engine:   "postgres"
				host:     "postgres"
				database: "shop"
				username: "vartrack"
				password: "VarTrack123"
			}
		},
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
			// Redis sink for the HASH suites: one hash per environment, database 2.
			redis: {
				tag:            "hash"
				hosts:          ["redis:6379"]
				database:       2
			}
		},
		{
			// Redis sink for the STRING suite: one string per key, database 3.
			redis: {
				tag:            "string"
				hosts:          ["redis:6379"]
				database:       3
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
			// An OCI registry (registry:2, no login): the rule's files are pushed as one artifact tagged with the environment.
			// `insecure` allows plain http for this local registry; a real one is https and has a username and a password.
			oci: {
				tag:        "config"
				repository: "registry:5000/vartrack/demo-config"
				base_path:  "config"
				insecure:   true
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
			datasource: "mongo"
			name:       "mongo-file"
			update_strategy:      "STRATEGY_FILE"
			destination_template: "files"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			platform:   "gitea"
			datasource: "redis-hash"
			repositories: ["vartrack-demo/demo-configs"]
		},
		{
			// Declared here and left out of the tenant's bundle.json on purpose: it names no environment and no file to read, so
			// the UI shows it refused, and says why. Step 7 of the tour (README.md) adds its entry to bundle.json.
			platform:   "gitea"
			datasource: "redis-string"
			data_structure: "STRING"
			repositories: ["vartrack-demo/demo-configs"]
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
			datasource: "oci-config"
			repositories: ["vartrack-demo/demo-configs"]
		},
		// Step 9 of the tour: two databases whose structure is a file in Git. The files are not there until that step.
		{
			platform:   "gitea"
			datasource: "sql-shop"
			update_strategy: "STRATEGY_SCHEMA"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "db/postgres.yaml"
			branch_map: {main: "default"}
			schema_shape:      "nested"
			strict_validation: true
			schema_map: [{match: "db/postgres.yaml", schema: "db/sql-schema.cue"}]
		},
		// Step 10 of the tour: config values in a table. The file is not there until that step.
		{
			platform:   "gitea"
			datasource: "sql-shop"
			name:       "sql-config"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "config/app.yaml"
			branch_map: {main: "default"}
			prune: true
		},
		// Step 11 of the tour: a database somebody built by hand, with customers in it. demo/postgres/init.sql makes it. The rule
		// takes it over: adopt says migration 0001_customers is what it already has, and pins the shape that was looked at.
		{
			platform:   "gitea"
			datasource: "sql-shop"
			name:       "sql-legacy"
			update_strategy: "STRATEGY_SCHEMA"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "db/legacy.yaml"
			branch_map: {main: "legacy"}
			destination_template: "{env}"
			adopt: {legacy: {through: "0001_customers", shape: "91cdbdbef73de5becaa0fbf2ef2182bc619b8b89ace5bad48701e4a54fa131e4"}}
			schema_shape:      "nested"
			strict_validation: true
			schema_map: [{match: "db/legacy.yaml", schema: "db/sql-schema.cue"}]
		},
		// Step 12 of the tour: production takes a change only after staging has it. The two databases are empty, init.sql makes them.
		{
			platform:   "gitea"
			datasource: "sql-shop"
			name:       "sql-orders"
			update_strategy: "STRATEGY_SCHEMA"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "db/orders.yaml"
			branch_map: {develop: "staging", main: "production"}
			destination_template: "orders_{env}"
			after: {production: "staging"}
			schema_shape:      "nested"
			strict_validation: true
			schema_map: [{match: "db/orders.yaml", schema: "db/sql-schema.cue"}]
		},
		{
			platform:   "gitea"
			datasource: "mongo"
			name:       "mongo-schema"
			update_strategy: "STRATEGY_SCHEMA"
			repositories: ["vartrack-demo/demo-configs"]
			file_name: "db/mongo.yaml"
			branch_map: {main: "default"}
			destination_template: "shop"
			schema_shape:      "nested"
			strict_validation: true
			self_heal:         true
			schema_map: [{match: "db/mongo.yaml", schema: "db/mongo-schema.cue"}]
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

	// The schema repository the gateway's schema-registry webhook (POST /webhooks/schema-registry) answers for: a push to it makes
	// the orchestrator read the tenant's bundle.json again at once, instead of after SCHEMA_TTL_SECONDS (step 7 of the tour).
	schema_registry: {
		platform: "gitea"
		repo:     "vartrack-demo/schemas"
		branch:   "main"
	}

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
