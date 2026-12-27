# gateway-service

The gateway-service is the HTTP ingress layer of varTrack. It receives webhooks from Git platforms, verifies them, and forwards them to the orchestrator-service via gRPC, which syncs every rule that reads the pushed repository.

---

## What it does

```
GitHub webhook  ──HTTPS──►  gateway-service  ──gRPC──►  orchestrator-service
                             :5657                         :50051
                                │
                             :9090  metrics + health
```

1. Receives a `push` or `pull_request` event
2. Verifies it with the secret of the platform its URL names
3. Forwards the payload to the orchestrator via gRPC
4. Returns `202 Accepted` — processing is async

---

## Routing

One webhook per repository. The URL names the platform the delivery comes from, and no rule:

```
POST /webhooks/platform/github
POST /webhooks/platform/gitea-team
```

The gateway checks the delivery with that platform's `secret`, then hands it to the orchestrator, which lists the rules of the platform and queues one sync for each whose `repositories` cover the pushed repository, for the tenant that owns it. Adding a rule on a repository that already has its webhook needs no new webhook; a rule that names no repository reads no push.

A push no rule reads is answered `200` with `no rule reads <repository>`: it was verified and understood, there is nothing to retry. The platform's name is the one in `config.cue` (`github`, or `gitea-team` for a second Gitea): two platforms of one type are two URLs, each with its own `secret`. If the rules of one platform name different `secret_manager`s the gateway refuses the platform, because a push names no rule to choose one by.

## Rate limits

Two limits, with two meanings. The **global** limit counts every delivery, verified or not, and protects the gateway itself: `gateway.rate_limit` in `config.cue` sets it (500 a second, burst 1000, by default; see [Gateway tuning](../configuration/bundle.md#gateway-tuning)). The **per-address** limit counts only the deliveries that fail verification (a wrong signature, a replay, an unknown platform): a sender that keeps failing is blocked with an exponential back-off, from its next delivery on. An organisation whose pushes all verify arrives from one address and is never slowed by it, however many repositories it sends for. Outside `APP_ENV=production` nothing is verified, so every delivery counts against the per-address limit.

## Running

```bash
APP_ENV=dev \
ORCHESTRATOR_ADDR=localhost:50051 \
CONFIG_PATH=config.cue \
go run ./gateway-service/cmd
```

### With Docker

```bash
docker run \
  -p 5657:5657 \
  -p 9090:9090 \
  -v ./config.cue:/config.cue:ro \
  -e APP_ENV=production \
  -e ORCHESTRATOR_ADDR=orchestrator:50051 \
  -e CONFIG_PATH=/config.cue \
  jarin-devoss/gateway-service:latest
```

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `APP_ENV` | `test` | `production` enables TLS and signature and replay checks; any other value skips both |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARN`, `ERROR` |
| `GATEWAY_ADDR` | `:5657` | Webhook listener |
| `ORCHESTRATOR_ADDR` | `localhost:50051` | gRPC address of the orchestrator |
| `CONFIG_PATH` | `config.cue` | CUE bundle path |
| `ADMIN_ADDR` | `:9090` | Metrics + health listener |
| `GRPC_TLS_CERT` | — | Client cert for mTLS outbound gRPC |
| `GRPC_TLS_KEY` | — | Client key for mTLS outbound gRPC |
| `GATEWAY_TLS_CERT` | — | Inbound TLS cert |
| `GATEWAY_TLS_KEY` | — | Inbound TLS key |
| `OPA_RELOAD_INTERVAL` | `30m` | How often an `auth.opa.policy_file` is re-read |

!!! warning
    Outside `APP_ENV=production` the gateway does not check webhook signatures or replays.

Every variable, with the observability ones, is in [Environment variables](../reference/environment-variables.md).

---

## API

### Webhook endpoint

```
POST /webhooks/platform/{platform}
```

| Status | Description |
|---|---|
| `202 Accepted` | Webhook forwarded to orchestrator; the body lists the syncs queued, one per rule that reads the repository |
| `200 OK` | Event type not handled (e.g. `ping`), or no rule reads the repository (`no rule reads <repository>`) |
| `400` | Bad request (missing header, invalid JSON, validation error) |
| `401` | Signature invalid or replay detected |
| `503` | The replay store (Redis) cannot be asked, so the delivery cannot be checked: retry (`GW_REPLAY_PROTECTION_UNAVAILABLE`) |
| `404` | No platform of that name in the bundle (`GW_PLATFORM_NOT_FOUND`) |
| `413` | Request body exceeds `max_webhook_body_bytes` |
| `429` | Global limit exceeded, or the sender's address is blocked for failed deliveries |
| `502` | gRPC call to orchestrator failed |
| `503` | Circuit breaker open |

### CLI API

```
POST /v1/cli/sync
POST /v1/cli/validate
POST /v1/cli/validate-config
GET  /v1/cli/tasks/{id}
GET  /v1/cli/tasks?tenant_id=&limit=
```

Used by `vt` and the web UI's Playground. Every request carries the caller's Git token; the rule's Git platform says what it may do, then OPA decides when configured — see [Authentication & Authorization](../configuration/auth.md). The request is then served by the orchestrator's `CLIService` over gRPC.

### OPA policy reload

```
POST /admin/opa/reload   # admin port; present when auth.opa is configured
```

`200` once the policy is recompiled; `422` with the compile error when it does not compile, the previous policy staying in force.

### Health

```
GET /health/liveness     # 200 while alive
GET /health/readiness    # 200 when orchestrator connection is ready
GET /metrics             # Prometheus metrics (port 9090)
```
