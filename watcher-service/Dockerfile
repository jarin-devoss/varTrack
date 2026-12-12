# ── Build stage ────────────────────────────────────────────────────────────────
FROM golang:1.27.5-alpine@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS builder

# The build context is the repository root: the watcher builds against the
# shared module in libs/go (its go.mod replaces vartrack/libs with ../libs/go).
WORKDIR /build

COPY libs/go/go.mod libs/go/go.sum libs/go/
COPY watcher-service/go.mod watcher-service/go.sum watcher-service/
WORKDIR /build/watcher-service
RUN go mod download

WORKDIR /build
COPY libs/go libs/go
COPY watcher-service watcher-service
WORKDIR /build/watcher-service

ARG VERSION=dev
ARG COMMIT=unknown

RUN CGO_ENABLED=0 GOOS=linux go build \
    -ldflags="-s -w -X main.version=${VERSION} -X main.commit=${COMMIT}" \
    -o /bin/watcher-service \
    ./cmd/

# ── Runtime stage ──────────────────────────────────────────────────────────────
FROM alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf AS runtime

ARG VERSION=dev
ARG COMMIT=unknown
ARG BUILD_DATE=unknown

LABEL org.opencontainers.image.title="vartrack-watcher-service" \
      org.opencontainers.image.description="VarTrack GitOps drift detector and self-healer" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${COMMIT}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="https://github.com/your-org/vartrack" \
      org.opencontainers.image.licenses="Apache-2.0"

# apk upgrade takes the distro's current packages: the base image is pinned by digest and
# can be behind its repository (openssl, zlib).
RUN apk upgrade --no-cache && \
    apk add --no-cache ca-certificates tzdata wget && \
    addgroup -S nonroot && adduser -S -G nonroot nonroot

COPY --from=builder /bin/watcher-service /watcher-service

# Admin server (health, metrics)
EXPOSE 9091

USER nonroot:nonroot

ENTRYPOINT ["/watcher-service"]
