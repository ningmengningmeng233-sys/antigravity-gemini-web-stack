# syntax=docker/dockerfile:1.7

# ─── Stage 1: Static Go Gateway Build ────────────────────────────────────────
FROM --platform=$BUILDPLATFORM golang:1.26-alpine AS builder

WORKDIR /src
COPY gateway/go.mod gateway/go.sum ./
RUN go mod download

COPY gateway/ ./
ARG TARGETARCH
RUN CGO_ENABLED=0 GOOS=linux GOARCH=${TARGETARCH:-amd64} go build \
    -trimpath \
    -ldflags="-s -w" \
    -o /out/gemini-web2api-go .

# ─── Stage 2: Minimal Python Runtime + Non-Root ──────────────────────────────
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WEBQUOTA_APP_DIR=/app \
    WEBQUOTA_DATA_DIR=/data \
    WEBQUOTA_ROOT=/data \
    GATEWAY_HOST=127.0.0.1 \
    GATEWAY_PORT=8083 \
    RELAY_HOST=0.0.0.0 \
    RELAY_PORT=8084

RUN groupadd -r -g 10001 webquota \
    && useradd -r -u 10001 -g webquota -d /app -s /usr/sbin/nologin webquota \
    && mkdir -p /app /data \
    && chown -R 10001:10001 /app /data

WORKDIR /app

COPY --from=builder --chown=10001:10001 /out/gemini-web2api-go /app/gemini-web2api-go
COPY --chown=10001:10001 tools/ /app/tools/
COPY --chown=10001:10001 scripts/docker-entrypoint.py /app/scripts/docker-entrypoint.py
COPY --chown=10001:10001 config.example.json stack-config.example.json /app/

RUN chmod 0755 /app/gemini-web2api-go /app/scripts/docker-entrypoint.py

USER 10001:10001

VOLUME ["/data"]
EXPOSE 8084

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python3", "-c", "import urllib.request, sys; r = urllib.request.urlopen('http://127.0.0.1:8084/_relay/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"]

ENTRYPOINT ["python3", "/app/scripts/docker-entrypoint.py"]
