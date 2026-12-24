# ─── Stage 1: Build ──────────────────────────────────────────────────────────
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS builder

WORKDIR /src

# Cache dependency installs separately from source code.
COPY package.json package-lock.json .npmrc ./
RUN npm ci --no-audit --no-fund

COPY . .
RUN npm run build

# ─── Stage 2: Runtime ────────────────────────────────────────────────────────
FROM nginx:1.31-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8 AS runtime

# The base image is pinned by digest and can be behind Alpine's repository.
RUN apk upgrade --no-cache

LABEL org.opencontainers.image.title="vartrack-ui" \
      org.opencontainers.image.description="VarTrack web UI — static SPA with a reverse proxy to the gateway, orchestrator and watcher"

# Upstreams the /api/<service> paths are proxied to, and the DNS server used
# to resolve them (Docker's embedded DNS by default). The nginx image renders
# /etc/nginx/templates/*.template with these values at container start.
ENV GATEWAY_URL=http://gateway:5657 \
    ORCHESTRATOR_URL=http://orchestrator-api:8000 \
    WATCHER_URL=http://watcher:9091 \
    RESOLVER=127.0.0.11

COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=builder /src/dist /usr/share/nginx/html

EXPOSE 8080
