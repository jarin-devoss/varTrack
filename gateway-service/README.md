# gateway-service

The **gateway-service** is the HTTP ingress layer of the VarTrack platform. It receives SCM webhooks (GitHub, GitLab, Bitbucket) over HTTPS, verifies them with the secret of the platform their URL names, and forwards them to the **orchestrator-service** via gRPC.

```
Webhook source  ──HTTPS──►  gateway-service  ──gRPC──►  orchestrator-service
                             (port 5657)                    (port 50051)
                                  │
                             admin + metrics
                             (port 9090)
```

---

## What it does

- Receives `push` and `pull_request` events from GitHub (and compatible SCM platforms)
- Looks up the platform named by the `{platform}` path segment in the CUE bundle, and verifies the delivery with its secret
- Verifies the webhook signature and forwards the payload to the orchestrator via gRPC
- Returns `202 Accepted` immediately — processing is async

### Routing

One webhook per repository. The URL names the platform the delivery comes from, and no rule:

```
POST /webhooks/platform/github
POST /webhooks/platform/gitea-team
```

The gateway reads the `config.cue` bundle to know which platforms are active, checks the delivery with the named platform's secret, and forwards it. The orchestrator queues one sync for every rule of that platform whose `repositories` cover the pushed repository, so adding a rule needs no new webhook. A push no rule reads is answered `200` with `no rule reads <repository>`. Two platforms of the same type are two URLs, each with its own `secret`.

**Rate limits.** The global limit (`gateway.rate_limit` in `config.cue`: 500 a second, burst 1000, by default) counts every delivery. The per-address limit counts only the deliveries that fail verification, so a busy organisation whose pushes verify is never slowed by it, and a sender that keeps sending bad signatures is blocked.

### CLI API

`POST /v1/cli/sync`, `/v1/cli/validate` and `/v1/cli/validate-config`, and `GET /v1/cli/tasks[/{id}]`, serve `vt` and the web UI's Playground. The caller sends their own Git token; the gateway asks the rule's Git platform who they are and what they may do (push access syncs, read access validates, dry-runs and reads tasks), and an optional OPA policy then decides with the whole request. See [Authentication & Authorization](../docs/configuration/auth.md).

### Shared Go module

The generated protobuf code and the `config.cue` loader live in `libs/go`, shared with the watcher. `go build` in this directory finds it through the `replace` in `go.mod`; the Docker image builds from the repository root for the same reason.

---

## Configuration

All configuration is provided through environment variables. An optional `.env` file in the working directory is loaded first; real environment variables always override it.

| Variable | Default | Description |
|---|---|---|
| `APP_ENV` | `test` | Runtime environment: `production` enables TLS and signature enforcement |
| `LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARN`, `ERROR` |
| `GATEWAY_ADDR` | `:5657` | Listen address for the main HTTP server |
| `ORCHESTRATOR_ADDR` | `localhost:50051` | gRPC address of the orchestrator-service |
| `CONFIG_PATH` | `config.cue` | Path to the CUE bundle file |
| `ADMIN_ADDR` | `:9090` | Listen address for metrics and health |
| `VAULT_SECRET` | — | Vault secret path (masked in logs) |
| `GRPC_TLS_CA` | — | CA cert for outbound gRPC TLS |
| `GRPC_TLS_CERT` | — | Client cert for mTLS |
| `GRPC_TLS_KEY` | — | Client key for mTLS |
| `GATEWAY_TLS_CERT` | — | Inbound TLS cert |
| `GATEWAY_TLS_KEY` | — | Inbound TLS key |
| `ENV_FILE` | — | Override path to the `.env` file |

> In `APP_ENV=production` the service refuses to start without TLS credentials, and webhook signature verification is mandatory.

### CUE Bundle (`CONFIG_PATH`)

The bundle declares platforms, datasources, and routing rules. Example:

```cue
bundle: {
  platforms: [{
    github: {
      endpoint:        "https://github.com"
      push_event_name: "push"
      pr_event_name:   "pull_request"
      secret:          {value: "my-webhook-secret"}
    }
  }]

  datasources: [{
    mongo: {
      endpoint: "mongodb://mongo:27017"
      database: "vartrack"
    }
  }]

  rules: [{
    platform:             "github"
    datasource:           "mongo"
    repositories:         ["my-org/*"]
    destination_template: "{env}-config"
    self_heal:            true
  }]
}
```

---

## API

### Webhook ingestion

```
POST /webhooks/platform/{platform}
```

Accepts a JSON webhook from the named platform; it names no rule.

**Required headers:**
- `Content-Type: application/json`
- Platform event header (e.g. `X-GitHub-Event: push`)

**Responses:**

| Status | Code | Description |
|---|---|---|
| `202 Accepted` | — | Webhook accepted and forwarded; the body lists the syncs queued, one per rule that reads the repository |
| `200 OK` | — | Event type not handled (e.g. `ping`) — ignored; or no rule reads the repository |
| `400 Bad Request` | `GW_PLATFORM_MISMATCH` | Missing platform event header |
| `400 Bad Request` | `GW_INVALID_JSON` | Body is not valid JSON |
| `400 Bad Request` | `GW_PAYLOAD_VALIDATION` | Missing required fields |
| `401 Unauthorized` | `GW_SIGNATURE_INVALID` | HMAC signature mismatch |
| `401 Unauthorized` | `GW_REPLAY_DETECTED` | Duplicate delivery or stale timestamp |
| `404 Not Found` | `GW_PLATFORM_NOT_FOUND` | No platform has the name in the URL |
| `429 Too Many Requests` | — | Global limit exceeded, or the sender is blocked for deliveries that failed verification |
| `502 Bad Gateway` | `GW_ORCHESTRATOR_ERROR` | gRPC call to orchestrator failed |
| `503 Service Unavailable` | `GW_ORCHESTRATOR_UNAVAILABLE` | Circuit breaker is open |

**Error response body:**
```json
{
  "code":    "GW_PLATFORM_NOT_FOUND",
  "message": "no platform named \"gitlab\"",
  "status":  404
}
```

### Schema-registry webhook

```
POST /webhooks/schema-registry
```

Triggers a schema repo re-clone in the orchestrator. Only `push` events are forwarded.

### Health probes

```
GET /health/liveness    # Always 200 while the process is alive
GET /health/readiness   # Checks gRPC connection + Vault
```

### Metrics

```
GET /metrics    # Prometheus metrics (port 9090)
```

---

## Running locally

```bash
# From the gateway-service directory
APP_ENV=test \
ORCHESTRATOR_ADDR=localhost:50051 \
CONFIG_PATH=../config.cue \
go run ./cmd/...
```

---

## Testing

```bash
# Unit tests — no external services needed
go test ./internal/...

# End-to-end tests — spins up a fake gRPC orchestrator in-process
go test ./e2e/...

# Everything
go test ./...
```

End-to-end scenarios covered: push events, ignored event types, unknown platforms, missing headers, invalid JSON, oversized bodies, replay attacks, signature verification, concurrent requests, and all health probe branches.

---

## Docker

```bash
# Build — from the repository root: the gateway builds against the shared libs/go
docker build -f gateway-service/Dockerfile -t vartrack/gateway-service:latest .

# Run
docker run \
  -p 5657:5657 \
  -p 9090:9090 \
  -v ./config.cue:/config.cue:ro \
  -e APP_ENV=production \
  -e ORCHESTRATOR_ADDR=orchestrator:50051 \
  -e CONFIG_PATH=/config.cue \
  vartrack/gateway-service:latest
```

---

## Architecture

```
cmd/
  main.go               # Startup, signal handling, graceful shutdown
  tls_credentials.go    # Rotating mTLS certificate loader (30 s interval)

internal/
  server.go             # HTTP/HTTPS server
  router.go             # Route wiring, lazy platform initialisation
  admin.go              # Admin server (metrics, pprof)

  config/
    env.go              # Environment variable loading
    loader.go           # CUE bundle parsing

  handlers/
    webhooks.go         # Webhook ingestion and gRPC forwarding
    health.go           # Liveness + readiness probes
    errors.go           # Structured error codes (GW_ prefix)

  middlewares/
    request_id.go       # X-Request-ID generation
    correlation.go      # X-Correlation-ID propagation
    replay_protection.go# Nonce tracking + timestamp windows
    rate_limit.go       # Global limit, and per-IP back-off for deliveries that fail verification
    circuit_breaker.go  # Orchestrator fault isolation
    security_headers.go # Defensive HTTP headers
    recovery.go         # Panic recovery

  models/
    bundle.go           # Platform and datasource lazy init + cache
    platform.go         # Platform interface + registry
    datasource.go       # Datasource naming helpers

  (the generated protobuf / gRPC code is the shared module ../libs/go/gen)

e2e/
  e2e_test.go                  # Core end-to-end suite
  webhook_scenarios_test.go    # Extended scenarios
  signature_verification_test.go
```

---

## Security

Webhook signatures (HMAC-SHA256), replay protection, and mTLS are all enforced when `APP_ENV=production`. They are bypassed in `test`/`dev` mode to allow local development without a webhook secret. See [SECURITY.md](../SECURITY.md) for details.
