# Multi-stage build for Strict Read-Only WhatsApp Bridge (Go + CGO/SQLite)
FROM golang:1.26-bookworm AS builder

WORKDIR /src
COPY whatsapp-mcp/whatsapp-bridge/go.mod whatsapp-mcp/whatsapp-bridge/go.sum ./
RUN go mod download

COPY whatsapp-mcp/whatsapp-bridge/ ./
RUN CGO_ENABLED=1 GOOS=linux go build -trimpath -o /out/whatsapp-bridge .

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libsqlite3-0 \
    tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 -s /bin/bash agy

WORKDIR /app
COPY --from=builder /out/whatsapp-bridge /app/whatsapp-bridge
RUN mkdir -p /app/store && chown -R agy:agy /app && chmod 700 /app/store

USER agy
ENV TZ=UTC

# Read-only REST API listens on 127.0.0.1:8080 inside container; SQLite DB is shared via volume
CMD ["/app/whatsapp-bridge"]
