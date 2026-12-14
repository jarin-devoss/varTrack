// app-settings.yaml.cue written in the file's own shape, for suite 15 (schema_shape: "nested").
app: {
	name:   string
	region: string
	env:    string
}

// The demo's file quotes its numbers and booleans ("10", "true"): the schema checks them as numbers
// and booleans all the same, and the file decides how each sink stores them.
database: {
	pool_size:          int & >=1
	max_connections:    int & >=1 & <=1000
	connect_timeout_ms: int & >=0
	password:           string @secret()
}

cache: {
	ttl_seconds: int & >=0
	backend:     string
}

api: {
	rate_limit: int & >=0
	timeout_ms: int & >=0
	version:    string
	secret_key: string @secret()
}

features: {
	dark_mode:  bool
	analytics:  bool
	debug_mode: bool
}

observability: {
	log_level:       string & =~"^(DEBUG|INFO|WARN|ERROR)$"
	service_mesh:    string
	tracing_enabled: bool
}
